#!/usr/bin/env python3
"""Per-document zstd baselines, with and without trained dictionaries -> results/dict_baseline.json.

Whole-archive coders compress better but must be decoded from the start; a trained dictionary lets every document be its
own zstd frame and still share context, so it supports single-execution access like PROV-PACK does. This script measures
it on the raw PROV-JSON files and on PROV-PACK's views, with identical settings for both:
  * one frame per document, levels 3 (the default) and 19 (the highest normal level);
  * no dictionary, or one trained (ZDICT) on a seeded sample of up to --train documents of the same corpus, at
    112,640 bytes (the zstd command line's default), 1 MiB and 8 MiB. A size the trainer cannot fill is recorded as is.
Sizes count every frame plus the dictionary; for PROV-PACK also the shared model, itself compressed at the same level.
Every frame is decompressed and compared with its input. Random-access latency (AgentDojo only, single process) uses the
same 1,000 executions as run_audit.py: read, decompress, parse, and check the sealed SHA-256 digest.
Corpora: AgentDojo upstream (whole) and OpenML light are the two reported; OpenML full is available with --only full but
was not measured for the paper, which takes its access latencies from run_direct_query.py, not from here.

usage: python3.15 audit/run_dict_baseline.py [--only agentdojo|light|full] [--limit N] [--out FILE] [--jobs 12]
"""
import argparse, hashlib, json, multiprocessing as mp, os, random, shutil, statistics, sys, time
from compression import zstd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_audit as A          # noqa: E402  (corpus rows, canonical form, the codec)
import run_benchmarks as B     # noqa: E402  (OpenML file lists)

C = A.C
WORK = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_dict")
DICT_SIZES = [0, 112_640, 1 << 20, 8 << 20]
LEVELS = [3, 19]
SEED = 42
_W = {}


def read(p):
    with open(p, "rb") as f:
        return f.read()


def init(dicts):
    _W["dicts"] = {k: zstd.ZstdDict(b) if b else None for k, b in dicts.items()}


def one(path):
    """Compressed size per (dictionary, level) for one document, and the number of round-trip failures."""
    data, out, fails = read(path), {}, 0
    for k, d in _W["dicts"].items():
        for lv in LEVELS:
            c = zstd.compress(data, level=lv, zstd_dict=d)
            fails += zstd.decompress(c, zstd_dict=d) != data
            out[f"{k}@{lv}"] = len(c)
    return len(data), out, fails


def train(paths, n):
    sample = [read(p) for p in random.Random(SEED).sample(paths, min(n, len(paths)))]
    dicts, info = {}, {}
    for size in DICT_SIZES:
        if not size:
            dicts["none"], info["none"] = b"", dict(requested=0, bytes=0, train_s=0.0)
            continue
        t = time.time()
        try:
            d = zstd.train_dict(sample, size).dict_content
        except Exception as e:                     # too little data for this size: say so, do not hide it
            info[f"d{size}"] = dict(requested=size, error=str(e))
            print("  dictionary", size, "failed:", e, flush=True)
            continue
        dicts[f"d{size}"] = d
        info[f"d{size}"] = dict(requested=size, bytes=len(d), train_s=time.time() - t, sample_docs=len(sample),
                                sample_bytes=sum(map(len, sample)))
        print("  dictionary", size, "->", len(d), f"{time.time() - t:.0f}s", flush=True)
    return dicts, info


def measure(paths, n_train, jobs):
    dicts, info = train(paths, n_train)
    tot, inb, fails = {}, 0, 0
    with mp.get_context("spawn").Pool(jobs, init, (dicts,)) as pool:
        for n, sizes, f in pool.imap_unordered(one, paths, chunksize=32):
            inb, fails = inb + n, fails + f
            for k, v in sizes.items():
                tot[k] = tot.get(k, 0) + v
    return dicts, dict(documents=len(paths), input_bytes=inb, failures=fails, dictionaries=info, frames_bytes=tot)


def latency(rows, raw, views, raw_dicts, view_dicts, codec):
    """Single-process random access to the executions run_audit.py samples: ms per execution."""
    pick = random.Random(SEED).sample(rows, min(1000, len(rows)))
    store = os.path.join(WORK, "latency")
    res = {}

    def timed(label, files, decode):
        for f in files:                            # same warm file cache for every variant
            read(f)
        lat = []
        for (ex, _, want, _), f in zip(pick, files):
            t = time.perf_counter()
            ok = decode(f) == want
            lat.append(time.perf_counter() - t)
            assert ok, (label, ex)
        lat.sort()
        res[label] = dict(median=1e3 * statistics.median(lat), p95=1e3 * lat[int(0.95 * len(lat))], n=len(lat))
        print("  latency", label, res[label], flush=True)

    def frames(tag, paths, d, lv):
        out = os.path.join(store, tag)
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out)
        fs = []
        for i, p in enumerate(paths):
            fs.append(os.path.join(out, f"{i}.zst"))
            with open(fs[-1], "wb") as f:
                f.write(zstd.compress(read(p), level=lv, zstd_dict=d))
        return fs

    def from_raw(b):
        json.loads(b)                              # an auditor needs the parsed graph, not only its bytes
        return hashlib.sha256(b).hexdigest()

    def from_view(b):
        return hashlib.sha256(C.canonical(codec.decompress(json.loads(b))).encode()).hexdigest()

    rp, vp = [r[1] for r in pick], [views[r[0]] for r in pick]
    timed("raw", rp, lambda f: from_raw(read(f)))
    timed("provpack", vp, lambda f: from_view(read(f)))
    for k in raw_dicts:
        d = zstd.ZstdDict(raw_dicts[k]) if raw_dicts[k] else None
        timed(f"raw+zstd {k}@19", frames(f"r{k}", rp, d, 19), lambda f: from_raw(zstd.decompress(read(f), zstd_dict=d)))
    for k in view_dicts:
        d = zstd.ZstdDict(view_dicts[k]) if view_dicts[k] else None
        timed(f"provpack+zstd {k}@19", frames(f"v{k}", vp, d, 19), lambda f: from_view(zstd.decompress(read(f), zstd_dict=d)))
    return res


def corpus(name, args):
    if name == "agentdojo":
        rows = A.load_rows(os.environ.get("AGENTDOJO_CORPUS", os.path.expanduser("~/.agentprov/corpora/agentdojo-upstream-head-rg1")), args.limit)
        named = [(r[0], r[1]) for r in rows]
    else:
        sub = dict((m.split("_")[-1], s) for m, s in B.CC18)[name]
        rows, files = None, sorted(B.cc18_files(sub))
        named = [(f"{i:06d}", f) for i, f in enumerate(files[:args.limit] if args.limit else files)]
    print(f"[{name}] {len(named)} documents", flush=True)
    root = os.path.join(WORK, f"{name}{args.limit or ''}")
    shutil.rmtree(root, ignore_errors=True)
    src, out = os.path.join(root, "src"), os.path.join(root, "struct")
    os.makedirs(src)
    for k, p in named:
        os.symlink(p, os.path.join(src, f"{k}.prov.json"))
    t = time.time()
    C.run_corpus(src, out, verify=False)
    print(f"[{name}] PROV-PACK {time.time() - t:.0f}s", flush=True)
    model = read(os.path.join(out, "compressed_corpus.json"))
    views = {k: os.path.join(out, "compressed_graphs", f"{k}.prov.json") for k, _ in named}
    raw_dicts, raw = measure([p for _, p in named], args.train, args.jobs)
    view_dicts, view = measure(list(views.values()), args.train, args.jobs)
    r = dict(documents=len(named), raw=raw, provpack=dict(view, model_bytes=len(model),
             model_zstd_bytes={str(lv): len(zstd.compress(model, level=lv)) for lv in LEVELS},
             plain_bytes=len(model) + view["input_bytes"]))
    if raw["failures"] or view["failures"]:
        sys.exit(f"{name}: round-trip failures")
    if rows:
        codec = C.ProvPackCodec.from_model_json(model.decode())
        r["latency_ms"] = latency(rows, raw, views, raw_dicts, view_dicts, codec)
    shutil.rmtree(root, ignore_errors=True)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["agentdojo", "light", "full"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--train", type=int, default=2000)
    ap.add_argument("--jobs", type=int, default=12)
    ap.add_argument("--out", default=os.path.join(A.FRAMEWORK, "results", "dict_baseline.json"))
    args = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    A.watchdog(45)
    res = dict(measured=time.strftime("%Y-%m-%d"), python=sys.version.split()[0], zstd=zstd.zstd_version, seed=SEED,
               train_docs=args.train, levels=LEVELS, dict_sizes=DICT_SIZES, limit=args.limit,
               prov_pack_sha256=hashlib.sha256(read(C.__file__)).hexdigest(), corpora={})
    for name in ([args.only] if args.only else ["light", "agentdojo", "full"]):
        res["corpora"][name] = corpus(name, args)
        with open(args.out, "w") as f:
            json.dump(res, f, indent=1)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
