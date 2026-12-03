#!/usr/bin/env python3
"""Run every benchmark the paper reports, safely, and collect the results in ../results.

What it measures, with the benchmark harness ../benchmark_prov_pack.py (unmodified):
  * OpenML-CC18 via openml-to-prov corpora v1.1 (Zenodo 10.5281/zenodo.23385491): light, scaled,
    large, full -> results/benchmark_results.json
  * AgentDojo upstream run logs from the AgentPROV collection (agentdojo-upstream-head v0.1.0,
    Zenodo 10.5281/zenodo.23794646): the whole corpus in one codec instance (the headline, marked
    is_pooled) plus one run per requested model (robustness points)
    -> results/llm/benchmark_results.json
  * the machine it ran on -> results/machine.json  (timings and memory are machine-specific)

Each corpus is benchmarked through a "view": a directory of symlinks to the PROV-JSON graphs only, so
non-PROV sidecars (corpus_manifest.json, conformance_report*.json, executions.jsonl, ...) are never
counted as graphs, whatever the harness's own exclusion list says.

Memory safety (a benchmark run caused a kernel panic on this machine on 2026-11-08):
  * one harness process at a time, in its own process group;
  * a job starts only when free+inactive memory (vm_stat) exceeds --start-gb;
  * the job is killed if its process-group RSS exceeds --cap-gb, or free+inactive falls below --floor-gb;
  * SIGTERM/SIGINT kill the running job's whole group before exiting.

Corpora: $OPENML_PROV_CORPORA (the extracted v1.1 corpora; default ../openml-to-prov-corpora-v1.1/extracted beside this
repository) and $AGENTDOJO_CORPUS (default ~/.agentprov/corpora/agentdojo-upstream-head-rg1).

usage: python3 audit/run_benchmarks.py [--only cc18|llm] [--cap-gb 45] [--floor-gb 20] [--start-gb 50]
Results already present for a corpus are reused; delete <results root>/runs/<name>/ to re-measure it.
"""
import argparse, hashlib, json, lzma, os, platform, re, shutil, signal, subprocess, sys, threading, time, zlib
from compression import zstd

HERE = os.path.dirname(os.path.abspath(__file__))
FRAMEWORK = os.path.dirname(HERE)
HARNESS, OUT = os.path.join(FRAMEWORK, "benchmark_prov_pack.py"), os.path.join(FRAMEWORK, "results")
CC18_ROOT = os.environ.get("OPENML_PROV_CORPORA", os.path.join(
    os.path.dirname(FRAMEWORK), "openml-to-prov-corpora-v1.1", "extracted"))
CC18 = [("prov_corpus_light", "prov_light_corpus"), ("prov_corpus_scaled", "prov_scaled_synthetic"),
        ("prov_corpus_large", "prov_large_synthetic"), ("prov_corpus_full", "prov_full_synthetic")]
AGENTDOJO = os.environ.get("AGENTDOJO_CORPUS", os.path.expanduser("~/.agentprov/corpora/agentdojo-upstream-head-rg1"))
AGENTDOJO_PROV_SPEC = "agentprov-prov/0.1"
WHOLE_NAME = "agentdojo_upstream_head"
RUNS = os.path.join(OUT, "runs")
VIEWS = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_views")
WORK = os.path.join(os.environ.get("TMPDIR", "/tmp"), "prov_pack_work")
CURRENT = {"proc": None}


def avail_gb():
    out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    ps = int(re.search(r"page size of (\d+)", out).group(1))
    pages = lambda k: int(re.search(k + r":\s+(\d+)", out).group(1))
    return (pages("Pages free") + pages("Pages inactive")) * ps / 1e9


def group_rss_gb(pgid):
    out = subprocess.run(["ps", "-axo", "pgid=,rss="], capture_output=True, text=True).stdout
    return sum(int(r) for g, r in (l.split() for l in out.splitlines() if l.strip()) if int(g) == pgid) / 2**20


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(5)
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def on_signal(*_):
    if CURRENT["proc"]:
        kill_group(CURRENT["proc"])
    sys.exit("stopped: running job killed")


def make_view(name, files):
    """Directory of symlinks, one per PROV graph, named so that basenames stay unique."""
    d = os.path.join(VIEWS, name)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d)
    for i, f in enumerate(sorted(files)):
        os.symlink(f, os.path.join(d, f"{i:06d}_{os.path.basename(f)}"))
    return d


def cc18_files(sub):
    root = os.path.join(CC18_ROOT, sub)
    out = []
    for dp, _, fns in os.walk(root):
        if os.path.abspath(dp) == os.path.abspath(root):
            continue                                   # corpus-root sidecars (manifest, conformance reports)
        out += [os.path.join(dp, f) for f in fns if f.endswith(".json") and not f.startswith("._")]
    return out


def agentdojo_rows():
    rows = []
    for line in open(os.path.join(AGENTDOJO, "executions.jsonl")):
        r = json.loads(line)
        p = (r.get("paths") or {}).get("prov", {}).get(AGENTDOJO_PROV_SPEC, {}).get("json")
        if p and os.path.exists(os.path.join(AGENTDOJO, p)):
            rows.append((os.path.join(AGENTDOJO, p), (r.get("cell") or {}).get("model") or "unknown"))
    return rows


def slug(model):
    return "model_" + re.sub(r"[^A-Za-z0-9.]+", "-", model).strip("-")


CODERS = {  # stdlib coders at their command-line default levels (gzip -6, xz -6, zstd -3)
    "gzip": lambda: zlib.compressobj(6, zlib.DEFLATED, 31),
    "xz": lambda: lzma.LZMACompressor(preset=6),
    "zstd": lambda: zstd.ZstdCompressor(level=3),
}


def entropy_sizes(*roots):
    """Bytes after each coder, over every file under `roots` as ONE stream (sorted paths, followed symlinks)."""
    files = []
    for root in roots:
        if os.path.isfile(root):
            files.append(root)
        else:
            files += sorted(os.path.join(dp, f) for dp, _, fns in os.walk(root, followlinks=True) for f in fns)
    sizes = {}

    def run(name):
        c, n = CODERS[name](), 0
        for f in files:
            with open(f, "rb") as fh:
                while chunk := fh.read(1 << 20):
                    n += len(c.compress(chunk))
        sizes[name] = n + len(c.flush())
    threads = [threading.Thread(target=run, args=(k,)) for k in CODERS]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    return sizes


def run_one(name, view, args, raw_entropy=True):
    out = os.path.join(RUNS, name)
    res = os.path.join(out, "benchmark_results.json")
    if os.path.exists(res) and json.load(open(res)).get("complete", True) \
            and "struct_xz_bytes" in json.load(open(res))["results"][0]:
        print(f"[skip] {name}: results present", flush=True)
        return json.load(open(res))
    while avail_gb() < args.start_gb:
        print(f"[wait] {name}: {avail_gb():.0f} GB free+inactive < {args.start_gb}", flush=True)
        time.sleep(30)
    os.makedirs(out, exist_ok=True)
    work = os.path.join(WORK, name)
    shutil.rmtree(work, ignore_errors=True)
    cmd = [sys.executable, HARNESS, "--corpus", view, "--output", out, "--work-dir", work, "--skip-figures"]
    log = open(os.path.join(out, "harness.log"), "w")
    t0 = time.time()
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True, cwd=FRAMEWORK)
    CURRENT["proc"] = proc
    peak = 0.0
    while proc.poll() is None:
        rss, a = group_rss_gb(proc.pid), avail_gb()
        peak = max(peak, rss)
        if rss > args.cap_gb or a < args.floor_gb:
            kill_group(proc)
            sys.exit(f"[abort] {name}: rss {rss:.1f} GB, free+inactive {a:.1f} GB -- job killed")
        time.sleep(5)
    CURRENT["proc"] = None
    if proc.returncode != 0 or not os.path.exists(res):
        shutil.rmtree(work, ignore_errors=True)
        sys.exit(f"[fail] {name}: harness exit {proc.returncode}; see {log.name}")
    r = json.load(open(res))
    row = r["results"][0]
    # Complementary entropy coding (not part of the method): on the structural artefact, and on the raw corpus.
    t1 = time.time()
    struct_out = os.path.join(work, f"{name}_struct")   # the payload the harness counts: tables + views
    for k, v in entropy_sizes(os.path.join(struct_out, "compressed_corpus.json"),
                              os.path.join(struct_out, "compressed_graphs")).items():
        row[f"struct_{k}_bytes"] = v
    if raw_entropy:
        for k, v in entropy_sizes(view).items():
            row[f"raw_{k}_bytes"] = v
    row["entropy_levels"] = "gzip -6, xz -6, zstd -3 (one stream per artefact)"
    json.dump(r, open(res, "w"), indent=1)
    shutil.rmtree(work, ignore_errors=True)
    print(f"[entropy] {name}: {time.time() - t1:.0f}s", flush=True)
    print(f"[done] {name}: {row['num_files']} graphs, {row['struct_reduction_percent']:.2f}% reduction, "
          f"{row['struct_roundtrip_failures']} failures, {time.time() - t0:.0f}s, peak group RSS {peak:.1f} GB",
          flush=True)
    return r


def machine():
    sc = lambda k: subprocess.run(["sysctl", "-n", k], capture_output=True, text=True).stdout.strip()
    hw = subprocess.run(["system_profiler", "SPHardwareDataType"], capture_output=True, text=True).stdout
    field = lambda k: (re.search(k + r":\s*(.+)", hw) or [None, ""])[1].strip()
    return dict(model_name=field("Model Name"), model_identifier=field("Model Identifier"),
                chip=field("Chip") or sc("machdep.cpu.brand_string"), cores_total=int(sc("hw.ncpu")),
                cores_performance=int(sc("hw.perflevel0.physicalcpu") or 0),
                cores_efficiency=int(sc("hw.perflevel1.physicalcpu") or 0),
                memory_gb=round(int(sc("hw.memsize")) / 2**30), macos=platform.mac_ver()[0],
                python=platform.python_version(), harness=os.path.relpath(HARNESS, os.path.dirname(FRAMEWORK)),
                harness_git=subprocess.run(["git", "-C", FRAMEWORK, "rev-parse", "--short", "HEAD"],
                                           capture_output=True, text=True).stdout.strip(),
                repo_dirty=bool(subprocess.run(["git", "-C", FRAMEWORK, "status", "--porcelain", "--untracked-files=no"],
                                               capture_output=True, text=True).stdout.strip()),
                code_sha256={f: hashlib.sha256(open(os.path.join(FRAMEWORK, f), "rb").read()).hexdigest()
                             for f in sorted(os.listdir(FRAMEWORK)) if f.endswith(".py") and not f.startswith("test_")},
                measured=time.strftime("%Y-%m-%d"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", choices=["cc18", "llm"])
    ap.add_argument("--cap-gb", type=float, default=45)
    ap.add_argument("--floor-gb", type=float, default=20)
    ap.add_argument("--start-gb", type=float, default=50)
    args = ap.parse_args()
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    os.makedirs(os.path.join(OUT, "llm"), exist_ok=True)
    json.dump(machine(), open(os.path.join(OUT, "machine.json"), "w"), indent=1)

    if args.only in (None, "cc18"):
        rows = []
        for name, sub in CC18:
            rows += run_one(name, make_view(name, cc18_files(sub)), args)["results"]
        json.dump(dict(benchmark_date=time.strftime("%Y-%m-%d"), complete=True,
                       corpus="openml-to-prov corpora v1.1 (10.5281/zenodo.23385491)",
                       reduction_definition="1 - output_bytes / input_bytes, input as distributed",
                       codec="v2", results=rows), open(os.path.join(OUT, "benchmark_results.json"), "w"), indent=1)

    if args.only in (None, "llm"):
        rows_all = agentdojo_rows()
        whole = run_one(WHOLE_NAME, make_view(WHOLE_NAME, [p for p, _ in rows_all]), args)["results"][0]
        by_model = {}
        for p, m in rows_all:
            by_model.setdefault(m, []).append(p)
        per_model = []
        for m in sorted(by_model):
            row = run_one(slug(m), make_view(slug(m), by_model[m]), args, raw_entropy=False)["results"][0]
            row["model"] = m
            per_model.append(row)
        whole = dict(whole, is_pooled=True, corpus_mode="AgentDojo upstream (whole corpus)")
        json.dump(dict(benchmark_date=time.strftime("%Y-%m-%d"), complete=True,
                       corpus="AgentPROV agentdojo-upstream-head v0.1.0 (10.5281/zenodo.23794646)",
                       pooled_definition="the is_pooled row is ONE codec instance over the whole corpus; "
                                         "per-model rows are separate codec instances, one per requested model",
                       reduction_definition="1 - output_bytes / input_bytes, input as distributed",
                       codec="v2", results=per_model + [whole]),
                  open(os.path.join(OUT, "llm", "benchmark_results.json"), "w"), indent=1)
    print("all requested benchmarks done", flush=True)


if __name__ == "__main__":
    main()
