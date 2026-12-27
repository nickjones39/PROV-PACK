"""Audit study of the paper: security queries over the compressed AgentDojo upstream corpus.

Corpus: AgentPROV agentdojo-upstream-head v0.1.0 (Zenodo 10.5281/zenodo.23794646), unpacked at $AGENTDOJO_CORPUS
(default ~/.agentprov/corpora/agentdojo-upstream-head-rg1); codec: ../prov_pack.py.

phase "compress": PROV-PACK's corpus runner writes the shared model (compressed_corpus.json) and one view file
                  per execution id (compressed_graphs/<execution id>.prov.json), so any execution can be
                  decompressed on its own.
phase "audit":    rebuild the codec from the persisted model alone, then for every execution decompress its view and
                  (A) integrity: sha256(canonical JSON) == the sealed digest in the corpus's executions.jsonl;
                  (B) injection trace: is there a causal PROV path from an apv:Untrusted entity to a sink
                      (apv:SendSink / apv:WriteSink), set against the checker's attack_succeeded outcome?
                  It also times the same queries on the raw files, and single-graph random access.
Writes results/llm/audit_result.json under the repository root. Timings are machine-specific.
Memory: a watchdog aborts above --cap-gb peak RSS. Check vm_stat free+inactive > 50 GB before running.

usage: python3 audit/run_audit.py [--cap-gb 24] [--limit N]
The compressed corpus is kept in $TMPDIR/prov_pack_audit and reused; delete it to start again or to change --limit.
"""
import hashlib, json, os, random, shutil, resource, statistics, sys, threading, time
from collections import Counter, defaultdict, deque

FRAMEWORK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, FRAMEWORK)
import prov_pack as C  # noqa: E402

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


def is_message_part(rec):
    return "apv:partOf" in rec and "apv:MessagePart" in qv(rec.get("prov:type"))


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
            # a message part stands for its message, and nothing else is merged: messages, model calls and tool
            # executions are also apv:partOf their pass, and the pass of the run, so following those links would
            # merge the whole run into one node and make any path trivial.
            part_of = qv(rec["apv:partOf"]) if is_message_part(rec) else ()
            if len(part_of) == 1 and isinstance(next(iter(part_of)), str):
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


def view_path(out, ex):
    return os.path.join(out, "struct", "compressed_graphs", f"{ex}.prov.json")


def compress(corpus, out, limit):
    """PROV-PACK's own corpus runner (plan, census, encode); one view file per execution id."""
    rows = load_rows(corpus, limit)
    src = os.path.join(out, "by_execution")
    shutil.rmtree(src, ignore_errors=True)
    os.makedirs(src)
    for ex, path, _, _ in rows:
        os.symlink(path, os.path.join(src, f"{ex}.prov.json"))
    t = time.time()
    C.run_corpus(src, os.path.join(out, "struct"), verify=False)
    model = os.path.join(out, "struct", "compressed_corpus.json")
    views = os.path.join(out, "struct", "compressed_graphs")
    outb = os.path.getsize(model) + sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(views) for f in fs)
    inb = sum(os.path.getsize(p) for _, p, _, _ in rows)
    r = dict(graphs=len(rows), input_bytes=inb, compressed_bytes=outb, reduction=1 - outb / inb,
             compress_s=time.time() - t, peak_rss_gb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30)
    json.dump(r, open(os.path.join(out, "compress_result.json"), "w"), indent=1)
    print(json.dumps(r, indent=1))


def audit(corpus, out, limit):
    rows = load_rows(corpus, limit)
    t = time.time()
    codec = C.ProvPackCodec.from_model_json(open(os.path.join(out, "struct", "compressed_corpus.json")).read())
    t_load = time.time() - t

    # (A) + (B) over the compressed corpus: sequential scan
    digest_ok = 0
    table = Counter()
    by_attack = defaultdict(Counter)
    t = time.time()
    for ex, _, want, cell in rows:
            doc = codec.decompress(json.load(open(view_path(out, ex))))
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
    for ex, _, want, _ in rnd:
            t = time.perf_counter()
            doc = codec.decompress(json.load(open(view_path(out, ex))))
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
    CORPUS = os.environ.get("AGENTDOJO_CORPUS", os.path.expanduser("~/.agentprov/corpora/agentdojo-upstream-head-rg1"))
    WORKDIR = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_audit")
    args = sys.argv[1:]
    limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 0
    cap = float(args[args.index("--cap-gb") + 1]) if "--cap-gb" in args else 24.0
    watchdog(cap)
    if not os.path.exists(os.path.join(WORKDIR, "compress_result.json")):
        compress(CORPUS, WORKDIR, limit)
    audit(CORPUS, WORKDIR, limit)
    r = json.load(open(os.path.join(WORKDIR, "audit_result.json")))
    r["compress"] = json.load(open(os.path.join(WORKDIR, "compress_result.json")))
    r["model_bytes"] = os.path.getsize(os.path.join(WORKDIR, "struct", "compressed_corpus.json"))
    out = os.path.join(FRAMEWORK, "results", "llm", "audit_result.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    json.dump(r, open(out, "w"), indent=1)
    print("wrote", out)
