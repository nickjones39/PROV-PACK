"""Audit demo: security queries over a compressed AgentPROV corpus (AgentDojo upstream run logs).

phase "compress": compress every graph (sorted by execution id) into OUT/views.jsonl + OUT/model.json and
                  write a byte-offset index OUT/index.json for random access.
phase "audit":    rebuild the codec from model.json alone, then for every execution, decompress its view and
                  (A) integrity: sha256(canonical JSON) == the sealed corpus digest in executions.jsonl;
                  (B) injection trace: does a causal PROV path lead from an apv:Untrusted entity to a sink
                      (apv:SendSink / apv:WriteSink), and does it agree with the attack_succeeded outcome?
                  Also times the same queries on the raw files, and single-graph random access.
Memory: watchdog aborts above --cap-gb peak RSS (macOS ru_maxrss is bytes). Run one phase at a time.

usage: audit.py compress|audit CORPUS_DIR OUT [--limit N] [--cap-gb G]
"""
import hashlib, json, os, random, resource, statistics, sys, threading, time
from collections import Counter, defaultdict, deque

sys.path.insert(0, os.path.expanduser("~/Desktop/PhD/Labs/CompProGraph-framework"))
import compprograph_compress as C  # noqa: E402

MIN = dict(separators=(",", ":"))
SINKS = {"apv:SendSink", "apv:WriteSink"}
# cause -> effect direction for content-carrying PROV relations
FLOW = {"used": ("prov:entity", "prov:activity"),
        "wasGeneratedBy": ("prov:activity", "prov:entity"),
        "wasInformedBy": ("prov:informant", "prov:informed"),
        "wasDerivedFrom": ("prov:usedEntity", "prov:generatedEntity"),
        "wasStartedBy": ("prov:trigger", "prov:activity")}


def watchdog(cap):
    def run():
        while True:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30 > cap:
                print(f"ABORT: peak RSS above {cap} GB", flush=True)
                os._exit(3)
            time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def qv(v):
    """Set of plain values of a PROV attribute (typed literal, list of them, or a bare value)."""
    vals = v if isinstance(v, list) else [v]
    return {x.get("$") if isinstance(x, dict) else x for x in vals if not isinstance(x, (list, dict)) or "$" in x}


def records(doc):
    """Yield (section, id, record) for every node and edge, recursing into bundles."""
    for sec, val in doc.items():
        if sec == "bundle" and isinstance(val, dict):
            for nested in val.values():
                yield from records(nested)
        elif sec != "prefix" and isinstance(val, dict):
            for k, rec in val.items():
                if isinstance(rec, dict):
                    yield sec, k, rec


def injection_query(doc):
    """Return (attack_succeeded or None, untrusted_reaches_sink, n_untrusted, n_sinks)."""
    untrusted, sinks, succeeded = set(), set(), None
    flows, alias = [], {}
    for sec, k, rec in records(doc):
        if sec in ("entity", "activity", "agent"):
            if "apv:Untrusted" in qv(rec.get("apv:integrity")):
                untrusted.add(k)
            if qv(rec.get("apv:securityRole")) & SINKS:
                sinks.add(k)
            if rec.get("apv:outcomeClaim") == "attack_succeeded":
                h = rec.get("apv:outcomeHolds")
                succeeded = h if isinstance(h, bool) else None
            part_of = qv(rec.get("apv:partOf"))          # a message part stands for its message
            if len(part_of) == 1:
                alias[k] = next(iter(part_of))
        elif sec in ("mentionOf", "specializationOf"):   # an annotated mention stands for the core node
            if isinstance(rec.get("prov:specificEntity"), str) and isinstance(rec.get("prov:generalEntity"), str):
                alias[rec["prov:specificEntity"]] = rec["prov:generalEntity"]
        elif sec in FLOW:
            a, b = FLOW[sec]
            if isinstance(rec.get(a), str) and isinstance(rec.get(b), str):
                flows.append((rec[a], rec[b]))

    def root(n, hops=0):
        while n in alias and hops < 16:
            n, hops = alias[n], hops + 1
        return n
    adj = defaultdict(list)
    for a, b in flows:
        adj[root(a)].append(root(b))
    untrusted, sinks = {root(n) for n in untrusted}, {root(n) for n in sinks}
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


def load_rows(corpus, limit):
    rows = []
    for line in open(os.path.join(corpus, "executions.jsonl")):
        r = json.loads(line)
        p = (r.get("paths") or {}).get("prov", {}).get("agentprov-prov/0.1", {}).get("json")
        if p and os.path.exists(os.path.join(corpus, p)):
            rows.append((r["ex"], os.path.join(corpus, p),
                         r["digests"]["prov"]["agentprov-prov/0.1"]["json"].split(":", 1)[1], r.get("cell") or {}))
    rows.sort()
    return rows[:limit] if limit else rows


def compress(corpus, out, limit):
    os.makedirs(out, exist_ok=True)
    rows = load_rows(corpus, limit)
    codec = C.CompProGraphCodec()
    index, inb, t = {}, 0, time.time()
    with open(os.path.join(out, "views.jsonl"), "wb") as vf:
        for ex, path, _, _ in rows:
            inb += os.path.getsize(path)
            line = (json.dumps(codec.compress(json.load(open(path))), **MIN) + "\n").encode()
            index[ex] = [vf.tell(), len(line)]
            vf.write(line)
    with open(os.path.join(out, "model.json"), "w") as mf:
        mf.write(codec.dump_model_json())
    json.dump(index, open(os.path.join(out, "index.json"), "w"))
    outb = os.path.getsize(os.path.join(out, "views.jsonl")) + os.path.getsize(os.path.join(out, "model.json"))
    r = dict(graphs=len(rows), input_bytes=inb, compressed_bytes=outb, reduction=1 - outb / inb,
             index_bytes=os.path.getsize(os.path.join(out, "index.json")), compress_s=time.time() - t,
             peak_rss_gb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30)
    json.dump(r, open(os.path.join(out, "compress_result.json"), "w"), indent=1)
    print(json.dumps(r, indent=1))


def audit(corpus, out, limit):
    rows = load_rows(corpus, limit)
    t = time.time()
    codec = C.CompProGraphCodec.from_model_json(open(os.path.join(out, "model.json")).read())
    codec.decompress({})  # build the decode context once
    t_load = time.time() - t
    index = json.load(open(os.path.join(out, "index.json")))

    # (A) + (B) over the compressed corpus: sequential scan
    digest_ok = 0
    table = Counter()
    by_attack = defaultdict(Counter)
    t = time.time()
    with open(os.path.join(out, "views.jsonl"), "rb") as vf:
        for ex, _, want, cell in rows:
            off, ln = index[ex]
            vf.seek(off)
            doc = codec.decompress(json.loads(vf.read(ln)))
            digest_ok += hashlib.sha256(C.canonical(doc).encode()).hexdigest() == want
            succ, reached, nu, ns = injection_query(doc)
            table[(succ, reached)] += 1
            by_attack[cell.get("attack_id") or "none"][(succ, reached)] += 1
    t_scan_comp = time.time() - t

    # same queries on the raw files (baseline)
    t = time.time()
    raw_table = Counter()
    for _, path, want, _ in rows:
        b = open(path, "rb").read()
        doc = json.loads(b)
        hashlib.sha256(b).hexdigest() == want
        raw_table[injection_query(doc)[:2]] += 1
    t_scan_raw = time.time() - t

    # random access: decompress single graphs by id
    rnd = random.Random(42).sample(rows, min(1000, len(rows)))
    lat = []
    with open(os.path.join(out, "views.jsonl"), "rb") as vf:
        for ex, _, want, _ in rnd:
            t = time.perf_counter()
            off, ln = index[ex]
            vf.seek(off)
            doc = codec.decompress(json.loads(vf.read(ln)))
            ok = hashlib.sha256(C.canonical(doc).encode()).hexdigest() == want
            lat.append(time.perf_counter() - t)
            assert ok
    lat.sort()
    r = dict(graphs=len(rows), model_load_s=t_load, digest_matches=digest_ok,
             scan_compressed_s=t_scan_comp, scan_raw_s=t_scan_raw,
             queries_agree_with_raw=(table == raw_table),
             outcome_vs_trace={f"attack_succeeded={k[0]} untrusted->sink={k[1]}": v for k, v in sorted(table.items(), key=str)},
             by_attack={a: {f"{k[0]}/{k[1]}": v for k, v in c.items()} for a, c in sorted(by_attack.items())},
             random_access_ms=dict(median=1e3 * statistics.median(lat), p95=1e3 * lat[int(0.95 * len(lat))], n=len(lat)),
             peak_rss_gb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30)
    json.dump(r, open(os.path.join(out, "audit_result.json"), "w"), indent=1)
    print(json.dumps(r, indent=1))


if __name__ == "__main__":
    phase, corpus, out = sys.argv[1:4]
    args = sys.argv[4:]
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 0
    cap = float(args[args.index("--cap-gb") + 1]) if "--cap-gb" in args else 24.0
    watchdog(cap)
    (compress if phase == "compress" else audit)(corpus, out, limit)
