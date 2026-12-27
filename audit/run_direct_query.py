#!/usr/bin/env python3
"""Injection-trace query evaluated directly on PROV-PACK views -> results/llm/direct_query.json.

run_audit.py rebuilds every document from its view and then runs `injection_query` on the rebuilt JSON. This script
answers the same query from the view itself: it never rebuilds a record. It uses what the codec already separated:
  * each template says, once, whether its records are untrusted, sinks or outcome claims (stable attributes), and where
    the endpoints of a relation sit among the per-record values (volatile attributes);
  * a record section is (ids, template runs, values), so node sections are scanned by template run and relation
    sections by reading two values per record;
  * relation sections are skipped altogether when a document holds no untrusted node or no sink.
Anything the fast path does not recognise (a section stored with the generic value code) is decoded with the codec's own
`vdec` and handled exactly as run_audit.py does, so the answer is always the reference answer.

Checks: for every execution the direct answer must equal `injection_query(decompress(view))` (all four fields).
Timings (single process, whole corpus, query only; files read once beforehand so every variant sees a warm cache):
  raw                 read + parse + query
  raw+zstd            read + zstd-decompress (dictionary) + parse + query
  provpack            read + parse view + decompress + query          (what run_audit.py does)
  provpack direct     read + parse view + direct query
  provpack+zstd direct  read + zstd-decompress view + parse + direct query
It also times single-execution access (fetch, decode, check the sealed digest) for the 1,000 executions run_audit.py
samples. The zstd settings (--dict-size, --level) are the per-document baseline's; dictionaries are trained as in
run_dict_baseline.py (same seed and sample). Timings are machine-specific: --keep builds the frames ahead of time and
--reuse times against them, so the timed run can be short and run on an otherwise idle machine.

Run run_audit.py first: this script reads the compressed corpus it leaves in $TMPDIR/prov_pack_audit/struct.

usage: python3.15 audit/run_direct_query.py [--limit N] [--struct DIR] [--dict-size 1048576] [--level 19] [--jobs 12]
                                      [--repeat 3] [--keep | --reuse]
"""
import argparse, hashlib, json, multiprocessing as mp, os, random, shutil, statistics, sys, time
from collections import defaultdict, deque
from compression import zstd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run_audit as A              # noqa: E402
import run_dict_baseline as DB     # noqa: E402

C = A.C
FLOW, SINKS, qv = A.FLOW, A.SINKS, A.qv
NODE = ("entity", "activity", "agent")
ALIAS = ("mentionOf", "specializationOf")
MARKERS = (C.NODE_MARKER, C.EDGE_MARKER)
WORK = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_direct")
_ABSENT = object()


class DirectQuery:
    """`injection_query` over a view, given the decoded model (global strings and templates)."""

    def __init__(self, codec):
        ctx = codec._ctx()
        self.T, self.templates = ctx["T"], ctx["templates"]
        self._node, self._pair = {}, {}
        self.skipped = 0            # documents whose relation sections were never read

    # -- per-template plans, computed once per template and reused across the corpus ------------------------------

    def _where(self, stable, vkeys, key):
        """How a record of this template carries `key`: ("s", value), ("v", position among its values) or None."""
        if key in stable:
            return ("s", stable[key])
        if key in vkeys:
            return ("v", vkeys.index(key))
        return None

    def node_plan(self, g):
        p = self._node.get(g)
        if p is None:
            stable, vkeys = self.templates[g]
            w = {k: self._where(stable, vkeys, k) for k in
                 ("apv:integrity", "apv:securityRole", "apv:outcomeClaim", "apv:outcomeHolds", "apv:partOf")}
            # only a message part stands for what it is part of (run_audit.is_message_part). The type is settled here
            # when it is stable; otherwise it is read per record
            ty = self._where(stable, vkeys, "prov:type")
            if ty is None or (ty[0] == "s" and "apv:MessagePart" not in qv(ty[1])):
                w["apv:partOf"] = None
            # a template none of whose records can matter is skipped by run length alone
            idle = all(x is None for x in w.values()) or (
                all(x is None or x[0] == "s" for x in w.values())
                and "apv:Untrusted" not in qv(stable.get("apv:integrity"))
                and not (qv(stable.get("apv:securityRole")) & SINKS)
                and stable.get("apv:outcomeClaim") != "attack_succeeded"
                and w["apv:partOf"] is None)
            w["prov:type"] = ty
            p = self._node[g] = (len(vkeys), None if idle else w)
        return p

    def pair_plan(self, g, a, b):
        p = self._pair.get((g, a, b))
        if p is None:
            stable, vkeys = self.templates[g]
            p = self._pair[(g, a, b)] = (len(vkeys), self._where(stable, vkeys, a), self._where(stable, vkeys, b))
        return p

    # -- the query ---------------------------------------------------------------------------------------------

    def query(self, view):
        if len(view) == 4:                                   # not a PROV document: no fast path
            return A.injection_query(C.vdec(view[2], self._resolver(view)))
        R = self._resolver(view)
        TT = view[1]
        untrusted, sinks, alias, state = set(), set(), {}, [None]
        edges = []                                           # relation sections, read only if they can matter

        def ids_of(x):
            if isinstance(x, dict):
                P = R(x["p"])
                return [P + str(n) for n in C._deltas_dec(x["d"])]
            return [R(r) for r in C._runs_dec(x)]

        def runs_of(ids, runs):
            return runs + [len(ids) - sum(runs[1::2])] if len(runs) % 2 else runs

        def get(w, cells, ci):
            """Value of an attribute for the record whose values start at cells[ci]."""
            if w is None:
                return _ABSENT
            return w[1] if w[0] == "s" else C.vdec(cells[ci + w[1]], R)

        def node_section(sec):
            ids_enc, runs, cells = sec
            ids = None
            n = sum(runs[1::2]) if len(runs) % 2 == 0 else None
            if n is None:                                    # the last run's length follows from the id count
                ids = ids_of(ids_enc)
                runs = runs_of(ids, runs)
            p = ci = 0
            for t in range(0, len(runs), 2):
                nv, w = self.node_plan(TT[runs[t]])
                cnt = runs[t + 1]
                if w is None:
                    p, ci = p + cnt, ci + cnt * nv
                    continue
                if ids is None:
                    ids = ids_of(ids_enc)
                for _ in range(cnt):
                    k = ids[p]
                    v = get(w["apv:integrity"], cells, ci)
                    if v is not _ABSENT and "apv:Untrusted" in qv(v):
                        untrusted.add(k)
                    v = get(w["apv:securityRole"], cells, ci)
                    if v is not _ABSENT and qv(v) & SINKS:
                        sinks.add(k)
                    if get(w["apv:outcomeClaim"], cells, ci) == "attack_succeeded":
                        h = get(w["apv:outcomeHolds"], cells, ci)
                        state[0] = h if isinstance(h, bool) else None
                    v = get(w["apv:partOf"], cells, ci)
                    if v is not _ABSENT and "apv:MessagePart" in qv(get(w["prov:type"], cells, ci)):
                        po = qv(v)
                        if len(po) == 1 and isinstance(next(iter(po)), str):
                            alias[k] = next(iter(po))
                    p, ci = p + 1, ci + nv

        def pair_section(sec, a, b, out):
            ids_enc, runs, cells = sec
            if len(runs) % 2:
                runs = runs_of(ids_of(ids_enc), runs)
            ci = 0
            for t in range(0, len(runs), 2):
                nv, wa, wb = self.pair_plan(TT[runs[t]], a, b)
                cnt = runs[t + 1]
                if wa is None or wb is None:
                    ci += cnt * nv
                    continue
                for _ in range(cnt):
                    x, y = get(wa, cells, ci), get(wb, cells, ci)
                    if isinstance(x, str) and isinstance(y, str):
                        out(x, y)
                    ci += nv

        def generic(name, val):
            """A section the codec stored with the value code: decode it and treat it as run_audit.py does."""
            if isinstance(val, dict) and len(val) == 1 and C.VALUE_MARKER in val:
                return                                       # a JSON array: holds no records
            if isinstance(val, dict) and len(val) == 1 and C.TEMPLATE_MARKER in val:
                dec = dict(self.templates[TT[val[C.TEMPLATE_MARKER]]][0])
            else:
                dec = C.vdec(val, R)
            if name == "prefix" or not isinstance(dec, dict):
                return
            for k, rec in dec.items():
                if not isinstance(rec, dict):
                    continue
                if name in NODE:
                    if "apv:Untrusted" in qv(rec.get("apv:integrity")):
                        untrusted.add(k)
                    if qv(rec.get("apv:securityRole")) & SINKS:
                        sinks.add(k)
                    if rec.get("apv:outcomeClaim") == "attack_succeeded":
                        h = rec.get("apv:outcomeHolds")
                        state[0] = h if isinstance(h, bool) else None
                    po = qv(rec["apv:partOf"]) if A.is_message_part(rec) else ()
                    if len(po) == 1 and isinstance(next(iter(po)), str):
                        alias[k] = next(iter(po))
                elif name in ALIAS:
                    x, y = rec.get("prov:specificEntity"), rec.get("prov:generalEntity")
                    if isinstance(x, str) and isinstance(y, str):
                        alias[x] = y
                elif name in FLOW:
                    a, b = FLOW[name]
                    if isinstance(rec.get(a), str) and isinstance(rec.get(b), str):
                        edges.append(("flow", rec[a], rec[b]))

        def body(b):
            for kr, val in b.items():
                name = R(int(kr))
                if isinstance(val, dict) and len(val) == 1 and C.BUNDLE_MARKER in val:
                    if name == "bundle":
                        for bb in val[C.BUNDLE_MARKER][1]:
                            body(bb)
                    continue
                if isinstance(val, dict) and len(val) == 1 and (C.NODE_MARKER in val or C.EDGE_MARKER in val):
                    val = val[C.NODE_MARKER] if C.NODE_MARKER in val else val[C.EDGE_MARKER]
                if isinstance(val, list):
                    if name in NODE:
                        node_section(val)
                    elif name in ALIAS:                      # in document order: a later alias replaces an earlier
                        pair_section(val, "prov:specificEntity", "prov:generalEntity", alias.__setitem__)
                    elif name in FLOW:
                        edges.append((name, val))            # deferred
                else:
                    generic(name, val)

        body(view[2])
        succeeded = state[0]

        flows = []

        def root(n, hops=0):
            while n in alias and hops < 16:
                n, hops = alias[n], hops + 1
            return n
        untrusted, sinks = {root(n) for n in untrusted}, {root(n) for n in sinks}
        if not untrusted or not sinks:                       # no path possible: the flow relations are never read
            self.skipped += 1
            return succeeded, False, len(untrusted), len(sinks)
        for e in edges:
            if e[0] == "flow":
                flows.append((e[1], e[2]))
            else:
                a, b = FLOW[e[0]]
                pair_section(e[1], a, b, lambda x, y: flows.append((x, y)))
        adj = defaultdict(list)
        for a, b in flows:
            adj[root(a)].append(root(b))
        seen, q = set(untrusted), deque(untrusted)
        reached = False
        while q:
            n = q.popleft()
            if n in sinks:
                reached = True
                break
            for m in adj.get(n, ()):
                if m not in seen:
                    seen.add(m)
                    q.append(m)
        return succeeded, reached, len(untrusted), len(sinks)

    def _resolver(self, view):
        T = self.T
        L = C._decode_local(view[0], T)
        return lambda r: L[r] if r >= 0 else T[-1 - r]


def read(p):
    with open(p, "rb") as f:
        return f.read()


def _frame(job):
    src, dst, level = job
    with open(dst, "wb") as f:
        f.write(zstd.compress(read(src), level=level, zstd_dict=_W.get("d")))
    return os.path.getsize(dst)


_W = {}


def _init(d):
    _W["d"] = zstd.ZstdDict(d) if d else None


def frames(paths, tag, d, level, jobs):
    """One zstd frame per file, written under WORK/tag; returns (frame paths, total frame bytes)."""
    out = os.path.join(WORK, tag)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    dst = [os.path.join(out, f"{i}.zst") for i in range(len(paths))]
    with mp.get_context("spawn").Pool(jobs, _init, (d,)) as pool:
        total = sum(pool.imap(_frame, [(s, t, level) for s, t in zip(paths, dst)], chunksize=64))
    return dst, total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--struct", default=os.path.join(os.path.dirname(WORK), "prov_pack_audit", "struct"),
                    help="the compressed corpus written by run_audit.py")
    ap.add_argument("--dict-size", type=int, default=1 << 20)
    ap.add_argument("--level", type=int, default=19)
    ap.add_argument("--jobs", type=int, default=12)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--keep", action="store_true", help="keep the zstd frames and dictionaries for a later --reuse run")
    ap.add_argument("--reuse", action="store_true", help="reuse frames and dictionaries kept by an earlier run")
    ap.add_argument("--out", default=os.path.join(A.FRAMEWORK, "results", "llm", "direct_query.json"))
    args = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    os.makedirs(WORK, exist_ok=True)

    rows = A.load_rows(os.environ.get("AGENTDOJO_CORPUS", os.path.expanduser("~/.agentprov/corpora/agentdojo-upstream-head-rg1")), args.limit)
    raw = [r[1] for r in rows]
    views = [os.path.join(args.struct, "compressed_graphs", f"{r[0]}.prov.json") for r in rows]
    model = read(os.path.join(args.struct, "compressed_corpus.json"))
    t = time.time()
    codec = C.ProvPackCodec.from_model_json(model.decode())
    dq = DirectQuery(codec)
    t_load = time.time() - t

    # 1. correctness: the direct answer equals the answer on the rebuilt document, for every execution
    agree = flagged = has_both = 0
    for p in views:
        view = json.loads(read(p))
        want = A.injection_query(codec.decompress(view))
        got = dq.query(view)
        agree += got == want
        flagged += bool(got[1])
        has_both += got[2] > 0 and got[3] > 0             # untrusted content and a sink are both present
        if got != want and agree > len(views) - 5:
            print("MISMATCH", p, got, want, flush=True)
    skipped, dq.skipped = dq.skipped, 0
    print(f"direct == rebuilt on {agree}/{len(views)} executions; flagged {flagged}; relations never read in {skipped}",
          flush=True)
    if agree != len(views):
        sys.exit("direct query disagrees with the reference query")

    # 2. the same zstd settings as the per-document baseline, for the raw files and for the views
    key = f"d{args.dict_size}" if args.dict_size else "none"
    tag = f"{key}@{args.level}.{len(rows)}"
    kept = os.path.join(WORK, "kept.json")
    if args.reuse:
        k = json.load(open(kept))
        if k["tag"] != tag:
            sys.exit(f"--reuse: kept frames are {k['tag']}, not {tag}")
        rd, vd = read(os.path.join(WORK, "rawz.dict")), read(os.path.join(WORK, "viewz.dict"))
        raw_z = [os.path.join(WORK, "rawz", f"{i}.zst") for i in range(len(raw))]
        view_z = [os.path.join(WORK, "viewz", f"{i}.zst") for i in range(len(views))]
        raw_zb, view_zb = k["raw_zb"], k["view_zb"]
    else:
        DB.DICT_SIZES[:] = [args.dict_size]
        rd = DB.train(raw, 2000)[0].get(key, b"") if args.dict_size else b""
        vd = DB.train(views, 2000)[0].get(key, b"") if args.dict_size else b""
        raw_z, raw_zb = frames(raw, "rawz", rd, args.level, args.jobs)
        view_z, view_zb = frames(views, "viewz", vd, args.level, args.jobs)
        if args.keep:
            for name, b in (("rawz.dict", rd), ("viewz.dict", vd)):
                with open(os.path.join(WORK, name), "wb") as f:
                    f.write(b)
            json.dump(dict(tag=tag, raw_zb=raw_zb, view_zb=view_zb), open(kept, "w"))
    zrd, zvd = (zstd.ZstdDict(rd) if rd else None), (zstd.ZstdDict(vd) if vd else None)

    # 3. timings: whole corpus, one process, query only
    variants = {
        "raw": (raw, lambda b: A.injection_query(json.loads(b))),
        "raw+zstd": (raw_z, lambda b: A.injection_query(json.loads(zstd.decompress(b, zstd_dict=zrd)))),
        "provpack": (views, lambda b: A.injection_query(codec.decompress(json.loads(b)))),
        "provpack direct": (views, lambda b: dq.query(json.loads(b))),
        "provpack+zstd direct": (view_z, lambda b: dq.query(json.loads(zstd.decompress(b, zstd_dict=zvd)))),
    }
    for files, _ in variants.values():                       # warm the file cache identically for every variant
        for f in files:
            read(f)
    times, tables = {k: [] for k in variants}, {}
    for _ in range(args.repeat):
        for name, (files, fn) in variants.items():
            t = time.perf_counter()
            res = [fn(read(f))[:2] for f in files]
            times[name].append(time.perf_counter() - t)
            tables[name] = hashlib.sha256(json.dumps(res).encode()).hexdigest()
            print(f"  {name:22s} {times[name][-1]:7.1f} s", flush=True)
    if len(set(tables.values())) != 1:
        sys.exit("variants disagree")

    # 4. single-execution access: fetch one execution and check its sealed digest (run_audit.py's 1,000 executions)
    pick = random.Random(42).sample(range(len(rows)), min(1000, len(rows)))
    raw_sha = lambda b: (json.loads(b), hashlib.sha256(b).hexdigest())[1]      # parsed, as an auditor needs it
    view_sha = lambda b: hashlib.sha256(C.canonical(codec.decompress(json.loads(b))).encode()).hexdigest()
    access = {
        "raw": (raw, raw_sha),
        "raw+zstd": (raw_z, lambda b: raw_sha(zstd.decompress(b, zstd_dict=zrd))),
        "provpack": (views, view_sha),
        "provpack+zstd": (view_z, lambda b: view_sha(zstd.decompress(b, zstd_dict=zvd))),
    }
    lat_ms = {}
    for name, (files, fn) in access.items():
        best = None
        for _ in range(args.repeat):
            lat = []
            for i in pick:
                t = time.perf_counter()
                ok = fn(read(files[i])) == rows[i][2]
                lat.append(time.perf_counter() - t)
                assert ok, (name, rows[i][0])
            lat.sort()
            m = dict(median=1e3 * statistics.median(lat), p95=1e3 * lat[int(0.95 * len(lat))], n=len(lat))
            best = m if best is None or m["median"] < best["median"] else best
        lat_ms[name] = best
        print(f"  access {name:22s} {best['median']:.2f} ms median, {best['p95']:.2f} ms p95", flush=True)

    r = dict(measured=time.strftime("%Y-%m-%d"), graphs=len(rows), limit=args.limit,
             prov_pack_sha256=hashlib.sha256(read(C.__file__)).hexdigest(),
             agree_with_rebuilt=agree, flagged=flagged, has_untrusted_and_sink=has_both, relations_never_read=skipped, all_variants_agree=True,
             model_load_s=t_load, zstd=dict(version=zstd.zstd_version, level=args.level, dict_requested=args.dict_size,
                                            raw_dict_bytes=len(rd), view_dict_bytes=len(vd)),
             bytes=dict(raw=sum(map(os.path.getsize, raw)), raw_zstd=raw_zb + len(rd),
                        provpack=sum(map(os.path.getsize, views)) + len(model),
                        provpack_zstd=view_zb + len(vd) + len(zstd.compress(model, level=args.level))),
             scan_s={k: min(v) for k, v in times.items()}, scan_s_all=times, repeats=args.repeat,
             access_ms=lat_ms)
    if not args.limit:
        with open(args.out, "w") as f:
            json.dump(r, f, indent=1)
        print("wrote", args.out)
    print(json.dumps({k: r[k] for k in ("bytes", "scan_s", "relations_never_read", "flagged")}, indent=1))
    if not (args.keep or args.reuse):
        shutil.rmtree(os.path.join(WORK, "rawz"), ignore_errors=True)
        shutil.rmtree(os.path.join(WORK, "viewz"), ignore_errors=True)


if __name__ == "__main__":
    main()
