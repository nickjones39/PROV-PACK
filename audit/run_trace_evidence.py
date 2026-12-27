#!/usr/bin/env python3
"""What the injection-trace paths rest on -> results/llm/trace_evidence.json.

AgentPROV gives every relation an evidence class (apv:Observed, apv:Derived or apv:Inferred). AgentDojo's logs do not
record what was sent to the model, so a model call's use of its context messages is inferred, by the rule
`agentdojo.context_is_prefix` (a call's input is every earlier message). This script runs run_audit.py's
`injection_query`, unchanged, on every raw graph three times:
  all          every relation, as in the audit
  no_context   without the relations that rest on that rule (a call's use of its context, and what follows from it)
  no_inferred  without any relation marked apv:Inferred
and counts the runs with a path in each, by attack outcome. It also counts the evidence classes of the relations that
state a model call's use of a context message, and the runs in which the query agrees with a rule that uses no relation
at all: some untrusted message comes before some sink action in message order. Counts only, so the result does not depend on the machine.

The corpus is read from $AGENTDOJO_CORPUS, as in run_audit.py.

usage: python3 audit/run_trace_evidence.py [--jobs 8]
"""
import argparse, json, multiprocessing as mp, os, re, time
from collections import Counter

import run_audit as A

CORPUS = os.environ.get("AGENTDOJO_CORPUS", os.path.expanduser("~/.agentprov/corpora/agentdojo-upstream-head-rg1"))
CONTEXT_RULE = "agentdojo.context_is_prefix@"     # listed in apv:method
CONTEXT_USE = "aprov.use_context@"                # apv:rule of `used` from a model call to a context message
VARIANTS = ("all", "no_context", "no_inferred")


def on_context(rec):
    return any(isinstance(m, str) and m.startswith(CONTEXT_RULE) for m in A.qv(rec.get("apv:method")))


def inferred(rec):
    return "apv:Inferred" in A.qv(rec.get("apv:evidenceClass"))


def without(doc, drop):
    """The document less the flow relations for which drop(record) holds, in bundles too."""
    out = {}
    for sec, val in doc.items():
        if sec == "bundle" and isinstance(val, dict):
            out[sec] = {k: without(b, drop) if isinstance(b, dict) else b for k, b in val.items()}
        elif sec in A.FLOW and isinstance(val, dict):
            out[sec] = {k: r for k, r in val.items() if not (isinstance(r, dict) and drop(r))}
        else:
            out[sec] = val
    return out


def message_no(node):
    m = re.match(r"x:m(\d+)", node)               # x:m3, its part x:m3-0 and mentions x:m3-0.mn-... are message 3
    return int(m.group(1)) if m else None


def untrusted_before_sink(doc):
    untrusted, sinks = [], []
    for sec, k, rec in A.records(doc):
        n = message_no(k) if sec == "entity" else None
        if n is not None:
            if "apv:Untrusted" in A.qv(rec.get("apv:integrity")):
                untrusted.append(n)
            if A.qv(rec.get("apv:securityRole")) & A.SINKS:
                sinks.append(n)
    return bool(untrusted and sinks) and min(untrusted) < max(sinks)


def one(row):
    with open(row[1], "rb") as f:
        doc = json.loads(f.read())
    classes = Counter()
    for sec, _, rec in A.records(doc):
        if sec == "used" and any(isinstance(r, str) and r.startswith(CONTEXT_USE) for r in A.qv(rec.get("apv:rule"))):
            classes["/".join(sorted(str(c) for c in A.qv(rec.get("apv:evidenceClass"))))] += 1
    succ, path = A.injection_query(doc)[:2]
    if succ is None:
        group = "no_outcome" if row[3].get("attack_id") else "benign"
    else:
        group = "succeeded" if succ else "failed"
    return group, (path, A.injection_query(without(doc, on_context))[1], A.injection_query(without(doc, inferred))[1]), classes, \
        path == untrusted_before_sink(doc)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--jobs", type=int, default=8)
    args = ap.parse_args()
    rows = A.load_rows(CORPUS, 0)
    runs, paths, classes, order = Counter(), {v: Counter() for v in VARIANTS}, Counter(), 0
    with mp.get_context("spawn").Pool(args.jobs) as pool:
        for group, found, c, same in pool.imap_unordered(one, rows, chunksize=64):
            runs[group] += 1
            classes += c
            order += same
            for v, hit in zip(VARIANTS, found):
                paths[v][group] += hit
    r = dict(measured=time.strftime("%Y-%m-%d"), graphs=len(rows), runs=dict(sorted(runs.items())),
             context_use_evidence=dict(classes), agree_with_message_order=order,
             paths={v: dict(total=sum(c.values()), **{g: c[g] for g in sorted(runs)}) for v, c in paths.items()})
    out = os.path.join(A.FRAMEWORK, "results", "llm", "trace_evidence.json")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w") as f:
        json.dump(r, f, indent=1)
    print(json.dumps(r, indent=1))


if __name__ == "__main__":
    main()
