#!/usr/bin/env python3
"""Compression and decompression times of the codec alone -> results/compress_times.json.

Needs the benchmark results: run audit/run_benchmarks.py first.

The benchmark harness (run_benchmarks.py -> benchmark_prov_pack.py) wraps compression in `tracemalloc` to record peak
memory and verifies every document in the same call, so the compression time it records is several times what the codec
needs on its own; its decompression time has neither overhead. This script times both steps the same way, with nothing
else in the call:
  compress     prov_pack.run_corpus(input, out, verify=False)     plan, encode, write the model and every view
  decompress   prov_pack.decompress_corpus(out, recon)            rebuild every document and write it
Each corpus runs in its own Python process, one at a time, single-threaded, on the same inputs in the same order as the
benchmark; the output size must equal the benchmark's `struct_bytes`, so the timed run is the measured one. Peak memory
stays the harness's `tracemalloc` figure; the peak resident size seen here is recorded too. Timings are machine-specific
(results/machine.json): run this on an otherwise idle machine. --merge combines separate passes (one --out file each):
the faster time of each step is reported, and every pass is kept under `passes`.

usage: python3.15 audit/run_compress_timing.py [--only light|scaled|large|full|agentdojo] [--out FILE]
       python3.15 audit/run_compress_timing.py --merge PASS1.json PASS2.json
"""
import argparse, contextlib, gc, hashlib, json, os, resource, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_audit as A          # noqa: E402  (the codec)
import run_benchmarks as B     # noqa: E402  (file lists and input order of the benchmark)

C = A.C
WORK = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_timing")
NAMES = ["light", "scaled", "large", "full", "agentdojo"]
BENCH = {"light": "prov_corpus_light", "scaled": "prov_corpus_scaled", "large": "prov_corpus_large",
         "full": "prov_corpus_full"}


def expected(name):
    """The benchmark's row for this corpus: the timed run must reproduce its file count and output size."""
    if name == "agentdojo":
        rows = json.load(open(os.path.join(A.FRAMEWORK, "results", "llm", "benchmark_results.json")))["results"]
        return next(r for r in rows if r.get("is_pooled"))
    rows = json.load(open(os.path.join(A.FRAMEWORK, "results", "benchmark_results.json")))["results"]
    return next(r for r in rows if r["corpus_mode"] == BENCH[name])


def one(name):
    files = [p for p, _ in B.agentdojo_rows()] if name == "agentdojo" \
        else B.cc18_files(dict(B.CC18)[BENCH[name]])
    view = B.make_view("timing_" + name, files)          # symlinks named and ordered as in the benchmark
    root = os.path.join(WORK, name)
    shutil.rmtree(root, ignore_errors=True)
    out, recon = os.path.join(root, "struct"), os.path.join(root, "recon")
    os.makedirs(root)
    with open(os.path.join(root, "codec.log"), "w") as log, contextlib.redirect_stdout(log):
        gc.collect()
        t = time.perf_counter()
        C.run_corpus(view, out, verify=False)
        t_comp = time.perf_counter() - t
        rss_comp = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        t = time.perf_counter()
        n = C.decompress_corpus(out, recon)
        t_dec = time.perf_counter() - t
    size = os.path.getsize(os.path.join(out, "compressed_corpus.json")) + sum(
        os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(os.path.join(out, "compressed_graphs")) for f in fs)
    shutil.rmtree(root, ignore_errors=True)
    shutil.rmtree(view, ignore_errors=True)
    print(json.dumps(dict(num_files=len(files), decompressed_files=n, struct_bytes=size, compress_s=t_comp,
                          decompress_s=t_dec, compress_peak_rss_mb=rss_comp / 2**20)))


def merge(paths, out):
    """The faster time of each step over several passes of the same codec, with every pass kept."""
    ps = [json.load(open(p)) for p in paths]
    for k in ("python", "prov_pack_sha256", "method"):
        if len({p[k] for p in ps}) != 1:
            sys.exit(f"passes differ in {k}")
    res = dict({k: ps[0][k] for k in ("measured", "python", "prov_pack_sha256", "method")},
               reported="the fastest pass for each step, the largest peak RSS", corpora={}, passes=[p["corpora"] for p in ps])
    for name in NAMES:
        rs = [p["corpora"][name] for p in ps]
        if len({(r["num_files"], r["decompressed_files"], r["struct_bytes"]) for r in rs}) != 1:
            sys.exit(f"{name}: passes differ in output")
        res["corpora"][name] = dict(rs[0], compress_s=min(r["compress_s"] for r in rs),
                                    decompress_s=min(r["decompress_s"] for r in rs),
                                    compress_peak_rss_mb=max(r["compress_peak_rss_mb"] for r in rs))
    with open(out, "w") as f:
        json.dump(res, f, indent=1)
    print("wrote", out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=NAMES)
    ap.add_argument("--one", choices=NAMES, help=argparse.SUPPRESS)
    ap.add_argument("--out", default=os.path.join(A.FRAMEWORK, "results", "compress_times.json"))
    ap.add_argument("--merge", nargs="+", metavar="PASS", help="combine pass files into --out instead of timing")
    args = ap.parse_args()
    if args.merge:
        return merge(args.merge, args.out)
    if args.one:
        return one(args.one)
    res = dict(measured=time.strftime("%Y-%m-%d"), python=sys.version.split()[0],
               prov_pack_sha256=hashlib.sha256(open(C.__file__, "rb").read()).hexdigest(),
               method="run_corpus(verify=False) and decompress_corpus, one process per corpus, no tracing", corpora={})
    for name in ([args.only] if args.only else NAMES):
        p = subprocess.run([sys.executable, os.path.abspath(__file__), "--one", name], capture_output=True, text=True)
        if p.returncode:
            sys.exit(f"{name}: failed\n{p.stderr[-2000:]}")
        r = json.loads(p.stdout.strip().splitlines()[-1])
        e = expected(name)
        if (r["num_files"], r["decompressed_files"], r["struct_bytes"]) != (e["num_files"], e["num_files"], e["struct_bytes"]):
            sys.exit(f"{name}: not the benchmark's output ({r} vs {e['num_files']} files, {e['struct_bytes']} bytes)")
        res["corpora"][name] = r
        print(f"[{name}] compress {r['compress_s']:.1f} s (benchmark, traced and verified: "
              f"{e['struct_compress_time_s']:.1f} s), decompress {r['decompress_s']:.1f} s "
              f"(benchmark: {e['struct_decompress_time_s']:.1f} s), peak RSS {r['compress_peak_rss_mb']:.0f} MB", flush=True)
        if not args.only:
            with open(args.out, "w") as f:
                json.dump(res, f, indent=1)
    print("wrote" if not args.only else "not written (--only):", args.out)


if __name__ == "__main__":
    main()
