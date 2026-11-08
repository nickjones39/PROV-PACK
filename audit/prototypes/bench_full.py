"""Full-corpus, streaming benchmark of codec variants with independent round-trip verification.

Variants: codec (current), sem (+semantic value encoding), edge (+edge-attribute templates), both.

Memory safety (after the 2026-11-08 kernel panic):
  * the parent makes itself a process-group leader and writes the pgid to OUTDIR/pgid; stop with
    kill -TERM -<pgid>. SIGTERM/SIGINT in the parent kills every child job.
  * each job is its own subprocess (no multiprocessing.Pool); concurrency is --workers (default 1),
    and a new job only starts when free+inactive memory exceeds --start-gb.
  * each job aborts itself (exit 3) when its peak RSS exceeds --cap-gb.
  * the parent polls vm_stat every 5 s and kills all jobs if free+inactive falls below --floor-gb.

usage: bench_full.py OUTDIR [--workers N] [--cap-gb G] [--floor-gb G] [--start-gb G] NAME=ROOT [...]
       bench_full.py --job OUTDIR NAME ROOT VARIANT CAP_GB      (internal)
"""
import glob, json, os, re, resource, signal, subprocess, sys, threading, time

HERE = os.path.dirname(os.path.abspath(__file__))
FRAMEWORK = os.path.expanduser("~/Desktop/PhD/Labs/CompProGraph-framework")
MIN = dict(separators=(",", ":"))
VARIANTS = ("codec", "sem", "edge", "both")


def avail_gb():
    out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    ps = int(re.search(r"page size of (\d+)", out).group(1))
    pages = lambda k: int(re.search(k + r":\s+(\d+)", out).group(1))
    return (pages("Pages free") + pages("Pages inactive")) * ps / 1e9


def job(outdir, name, root, variant, cap_gb):
    sys.path.insert(0, FRAMEWORK)
    sys.path.insert(0, HERE)
    import compprograph_compress as C
    import sem
    import edgetpl

    def watchdog():
        while True:
            if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30 > cap_gb:  # bytes on macOS
                json.dump(dict(name=name, variant=variant, error=f"aborted: RSS above {cap_gb} GB"),
                          open(os.path.join(outdir, f"{name}.{variant}.error.json"), "w"))
                os._exit(3)
            time.sleep(1)
    threading.Thread(target=watchdog, daemon=True).start()

    files = sorted(f for f in glob.glob(os.path.join(root, "**", "*.json"), recursive=True)
                   if not os.path.basename(f).startswith("._") and C.is_corpus_prov_file(f))
    codec = C.CompProGraphCodec()
    if variant in ("edge", "both"):
        edgetpl.install(codec)
    use_sem = variant in ("sem", "both")
    vpath = os.path.join(outdir, f"{name}.{variant}.views.jsonl")
    inb = minb = vb = 0
    t = time.time()
    with open(vpath, "w") as out:                       # stream: one document in memory at a time
        for f in files:
            inb += os.path.getsize(f)
            d = json.load(open(f))
            minb += len(json.dumps(d, **MIN))
            s = json.dumps(codec.compress(sem.sem_encode(d) if use_sem else d), **MIN)
            vb += len(s)
            out.write(s + "\n")
    model = codec.dump_model_json()
    t_comp = time.time() - t
    mb = len(model)
    del codec
    t = time.time()
    dec = C.CompProGraphCodec.from_model_json(model)    # rebuilt from the serialized model alone
    del model
    fails = 0
    with open(vpath) as vin:
        for f, line in zip(files, vin):
            got = dec.decompress(json.loads(line))
            if use_sem:
                got = sem.sem_decode(got)
            if C.canonical(got) != C.canonical(json.load(open(f))):
                fails += 1
    t_ver = time.time() - t
    os.remove(vpath)
    r = dict(name=name, variant=variant, docs=len(files), input_bytes=inb, minified_bytes=minb,
             view_bytes=vb, model_bytes=mb, out_bytes=vb + mb, reduction=1 - (vb + mb) / inb,
             reduction_vs_minified=1 - (vb + mb) / minb, roundtrip_failures=fails,
             compress_s=t_comp, verify_s=t_ver,
             peak_rss_gb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**30)
    json.dump(r, open(os.path.join(outdir, f"{name}.{variant}.json"), "w"), indent=1)


def main(argv):
    outdir = argv[0]
    opts = dict(workers=1, cap_gb=24.0, floor_gb=20.0, start_gb=50.0)
    rest, i = [], 1
    while i < len(argv):
        if argv[i].startswith("--"):
            opts[argv[i][2:].replace("-", "_")] = float(argv[i + 1]); i += 2
        else:
            rest.append(argv[i]); i += 1
    os.makedirs(outdir, exist_ok=True)
    os.setpgrp()
    open(os.path.join(outdir, "pgid"), "w").write(str(os.getpgrp()))
    procs = {}

    def kill_all(*_):
        for p in procs.values():
            p.kill()
        print("stopped: all jobs killed", flush=True)
        sys.exit(1)
    signal.signal(signal.SIGTERM, kill_all)
    signal.signal(signal.SIGINT, kill_all)

    queue = [(n, r, v) for n, r in (a.split("=", 1) for a in rest) for v in VARIANTS
             if not os.path.exists(os.path.join(outdir, f"{n}.{v}.json"))]
    while queue or procs:
        a = avail_gb()
        if a < opts["floor_gb"]:
            print(f"memory floor hit ({a:.1f} GB free+inactive): killing all jobs", flush=True)
            kill_all()
        for key, p in list(procs.items()):
            if p.poll() is not None:
                del procs[key]
                res = os.path.join(outdir, f"{key[0]}.{key[1]}.json")
                if os.path.exists(res):
                    r = json.load(open(res))
                    print(f"{r['name']:26s} {r['variant']:5s} docs={r['docs']:6d} in={r['input_bytes']/1e9:6.2f}GB "
                          f"red={r['reduction']:6.1%} vs-min={r['reduction_vs_minified']:6.1%} "
                          f"fails={r['roundtrip_failures']} t={r['compress_s']:5.0f}s rss={r['peak_rss_gb']:5.1f}GB",
                          flush=True)
                else:
                    print(f"{key[0]} {key[1]}: FAILED (exit {p.returncode})", flush=True)
                    vp = os.path.join(outdir, f"{key[0]}.{key[1]}.views.jsonl")
                    if os.path.exists(vp):
                        os.remove(vp)
        if queue and len(procs) < opts["workers"] and a > opts["start_gb"]:
            n, r, v = queue.pop(0)
            procs[(n, v)] = subprocess.Popen([sys.executable, __file__, "--job", outdir, n, r, v, str(opts["cap_gb"])])
            continue
        time.sleep(5)


if __name__ == "__main__":
    if sys.argv[1] == "--job":
        job(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], float(sys.argv[6]))
    else:
        main(sys.argv[1:])
