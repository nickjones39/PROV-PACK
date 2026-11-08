# PROV-PACK

[![DOI](https://zenodo.org/badge/1257770913.svg)](https://doi.org/10.5281/zenodo.20651569)

**Lossless structural compression for PROV-JSON provenance corpora.**

PROV-PACK removes the redundancy that is endemic to machine-generated
[PROV-JSON](https://www.w3.org/Submission/prov-json/) provenance graphs —
repeated identifiers, structurally identical node records, and verbosely
repeated relation keys — while keeping the result **exactly reversible**.
Reconstruction is verified by a canonical-JSON round trip (object member order
is not semantically meaningful in PROV-JSON, so canonical equality is the
definition of losslessness used throughout).

It is evaluated with **one codec, one configuration and no per-corpus tuning**
(all results verified lossless, **0 round-trip failures**, structural stage only):

| Corpus | Graphs | Input | Reduction | Earlier codec (CompProGraph 1.0) |
|---|---:|---:|---:|---:|
| AgentDojo upstream run logs as AgentPROV PROV-JSON (`upstream-head`) | 36,666 | 7.86 GB | **90.6%** | 66.3% |
| OpenML-CC18, OpenML-to-PROV v1.1 — light | 72 | 2.52 MB | **89.9%** | 73.0% |
| OpenML-CC18, OpenML-to-PROV v1.1 — scaled | 10,368 | 341 MB | **91.0%** | — |
| OpenML-CC18, OpenML-to-PROV v1.1 — large | 24,624 | 810 MB | **90.9%** | — |
| OpenML-CC18, OpenML-to-PROV v1.1 — full | 76,032 | 2.50 GB | **90.9%** | — |
| AgentDojo-PROV, six models, pooled (`corpus-prov/`) | 17,664 | 101 MB | **77.8%** (76.1–79.1% per model) | 67.6% |

Reduction is `1 − output/input` bytes on disk, where the output is every
per-document view plus the model, all minified JSON. The OpenML inputs are
pretty-printed (minifying alone saves ~18%); the upstream AgentPROV input is
already minified, so all of its reduction is structural. The "earlier codec"
column for the OpenML v1.1 rows is filled only where it was measured here; the
v1 OpenML corpora gave 72.7 / 72.4 / 72.1 / 71.4% with that codec. The six
AgentDojo-PROV models are compressed as six independent corpora, each with its
own model, which is why they share less than the larger corpora.

> **Scope / honesty note.** The reported figures are the **structural stage
> only**; no general-purpose entropy coder (gzip/zstd/xz/brotli) is used by the
> codec or included in them. The output is plain, transparent JSON and is
> *complementary* to entropy coding: on the v1.1 light corpus, gzip -9 on top
> gives 97.8% and xz -9e 98.2% total (xz on the raw corpus alone: 96.9%). That
> headroom is documented, not claimed as part of the structural result.

---

## Related repositories

| Repository | Contents |
|------------|----------|
| **`nickjones39/CompProGraph`** (this repo, public) | The **codec and the evaluation harness**: compress, decompress, verify, round-trip tests, and the benchmark that produces the reported numbers. |
| **`nickjones39/CompProGraph-manuscript`** (private) | The **paper and its toolchain**: the IEEE TAI manuscript (`TAI_template.tex`, `references.bib`, figures) and the figure scripts (`make_figures.py`, `make_concept_figures.py`). |

The division of labour is deliberate: every benchmark number quoted in the paper
is produced *here*, by `benchmark_prov_pack.py`; the manuscript repo only
consumes the `benchmark_results.json` this harness emits and renders it. See
[Corpora](#corpora) for the separately released datasets.

---

## How it works

One codec, one configuration (`prov_pack.py`), four groups of lossless
transforms. Nothing in it names a corpus-specific key, value or file.

1. **String atoms, global or document-local.** Every JSON string, including
   every object key, becomes a small integer reference. A string used by two or
   more documents is stored once in the corpus-wide dictionary (the *model*); a
   string used by one document only is stored once in that document's own local
   table. Global ids are assigned by descending corpus frequency.
2. **Identifier splitting and hex packing.** A long document-local identifier
   whose prefix (up to its last `/`, `.`, `:` or `#`) or suffix is shared is
   stored as `[ref(prefix), ref(suffix)]` (e.g. `e:model/` + `<run>_fold1`).
   Lowercase hex runs of 32+ digits are stored as base64url.
3. **Record templates with data-driven volatility.** Every section that maps ids
   to JSON objects (entities, activities, agents, *every* relation type, and any
   other such section) is template-encoded. A record's *stable* attributes (key
   and value) plus the sorted list of its *volatile* keys form a template,
   interned once corpus-wide; the record stores only its template and the bare
   values of its volatile keys. Which keys are volatile is **inferred from the
   data**: a key is volatile when fewer than 95% of its occurrences carry a
   value already seen in an earlier document. The inferred set is written into
   the model. Templates that would serve a single document fall back to a lean
   template (only the near-constant keys stay in it), and object sections shared
   by several documents (e.g. an identical `prefix` map) become templates too.
4. **Compact value and id code.** Values use a type-directed code (string → int
   reference, integer → its decimal text, float/bool/null → itself, array →
   array, object → `{ref(key): value}`, typed literal `{"$": v, "type": t}` →
   `{"t<ref(t)>": ref(v)}`); records are grouped by template; record-id lists use
   runs, and ids of the form `<prefix><n>` are stored as the prefix plus
   run-length-coded deltas.

`run_corpus` (the CLI and the benchmark) makes two read-only passes before it
encodes: one to learn string document frequencies and attribute volatility, one
to count template usage. `ProvPackCodec.compress()` also works without them
(online), with somewhat lower ratios. Bundles are encoded recursively. Any JSON
object round-trips exactly; the transforms only change how much is saved — see
[Compatibility](#compatibility).

---

## Repository layout

| Path | Purpose |
|------|---------|
| `prov_pack.py` | The codec. Importable **library API** + a `compress`/`decompress`/`verify` CLI. |
| `benchmark_prov_pack.py` | Reproducible benchmarking suite (% reduction, runtime, memory, losslessness; emits JSON + LaTeX tables + figures). |
| `test_generic_provjson.py` | Round-trip tests on spec-style W3C PROV-JSON (typed literals, all relation types, bundles) + an OpenML non-regression check. |
| `LICENSE`, `CITATION.cff`, `.zenodo.json` | Software-release metadata for the archived version (see [Citation](#citation)). |
| `corpus-prov/<model>/` | **AgentDojo-PROV** — real LLM-agent provenance, six models (`prov-deepseek-chat`, `prov-gpt-5-nano`, `google_gemini-2.5-flash`, `meta-llama_llama-3.3-70b-instruct`, `qwen_qwen-2.5-72b-instruct`, `z-ai_glm-4.6`; 2,944 PROV graphs each under `prov/`). Each graph ships next to a `*.transcript.json` and a `manifest.json` that are **not** PROV-JSON and are skipped automatically (see below). *Local only — see [Corpora](#corpora).* |
| `prov_corpus_light/` | Small OpenML sample corpus (72 PROV graphs, one per CC18 task) — good for quick tests. *Local only.* |
| `prov_corpus_scaled/`, `prov_corpus_large/`, `prov_corpus_full/` | Larger OpenML corpora for scaling experiments. *Local only.* |
| `results/` | Benchmark output (`benchmark_results.json`, LaTeX tables, figures). *Generated, not tracked.* |

### Corpora

**The corpora are present in a local working copy but are not distributed via
git.** `corpus-prov/`, `prov_corpus_*/` and `results/` are gitignored: together
they run to roughly **4.6 GB**, far past what belongs in a repository. Clone this
repo, then obtain the data separately — each corpus has its own release:

| Corpus | Source |
|--------|--------|
| **AgentDojo-PROV** → `corpus-prov/<model>/` | Released separately as a Zenodo data release — [10.5281/zenodo.20955507](https://doi.org/10.5281/zenodo.20955507) (`jones2026agentdojoprov`), repo [`nickjones39/agentdojo-prov`](https://github.com/nickjones39/agentdojo-prov). |
| **OpenML-CC18, v1.1** (used for the reported numbers) | OpenML-to-PROV corpora v1.1, Zenodo [10.5281/zenodo.23385491](https://doi.org/10.5281/zenodo.23385491): `prov_light_corpus`, `prov_scaled_synthetic`, `prov_large_synthetic`, `prov_full_synthetic`. v1.1 adds a `conformance_report_full.json` sidecar (light, full), which discovery skips. |
| **AgentDojo upstream-head** (AgentPROV PROV-JSON) | AgentDojo upstream run logs converted to AgentPROV PROV-JSON (`agentprov-prov-0.1`, 36,666 graphs). Release reference to be added by the author. |
| **OpenML-CC18** → `prov_corpus_{light,scaled,large,full}/` | Exported from OpenML-CC18 runs by **openml-to-prov**, released separately on Zenodo — [10.5281/zenodo.20470438](https://doi.org/10.5281/zenodo.20470438) (`jones2026openmltoprov`), repo [`nickjones39/openml-to-prov`](https://github.com/nickjones39/openml-to-prov). |

Nothing in the codec or the benchmark is specific to these two datasets: both
take a directory of PROV-JSON documents, so you can point them at your own
corpus and get the same guarantees (the *ratio* will depend on your data — see
[Compatibility](#compatibility)).

For OpenML development work use `prov_corpus_light` (72 graphs). The
`prov_corpus_{scaled,large,full}` corpora exist only for the scaling experiments
and are slow to run; the six AgentDojo-PROV corpora are fast enough to benchmark
directly.

---

## Requirements

- **Python 3.8+** (developed on 3.10; the test suite passes on 3.9 and 3.15). The codec itself uses only the standard
  library — **no third-party dependencies** for compression/decompression.
- **Optional**, only for the figures the benchmark emits: `matplotlib` and
  `numpy`. Pass `--skip-figures` and you need neither.

```bash
# Core codec + benchmark numbers: nothing to install.
# Only if you want the benchmark figures:
pip install matplotlib numpy
```

---

## Library / API usage

`prov_pack` is a clean, filesystem-free library so you can embed the
codec in other projects. Import it and work directly on parsed JSON (Python
dicts) — both the compressed *views* and the *model* are plain JSON-serialisable
structures you can persist however you like.

### 1. One self-contained document

The simplest entry point. The returned package round-trips entirely on its own
(it embeds the minimal model the document needs):

```python
import json
import prov_pack as pp

doc = json.load(open("graph.prov.json"))          # a parsed PROV-JSON document

package = pp.compress_document(doc)               # JSON-serialisable dict
json.dump(package, open("graph.pp.json", "w"))    # persist anywhere

restored = pp.decompress_document(package)        # exact inverse
assert pp.canonical(restored) == pp.canonical(doc)
```

### 2. Many documents sharing one model (recommended for corpora)

This is where cross-document de-duplication happens: structure discovered in one
document is reused by the next. Compress everything against one
`ProvPackCodec`, then persist the per-document **views** alongside the single
shared **model**.

```python
import prov_pack as pp

codec = pp.ProvPackCodec()
codec.fit(list(docs.values()))    # optional, recommended: read-only planning passes
views = {name: codec.compress(doc) for name, doc in docs.items()}   # docs: dict[str, dict]
model = codec.dump_model()        # global strings, templates, inferred volatility

# ... persist `views` (per document) and `model` (once) ...

# Later, in any process:
codec2 = pp.ProvPackCodec.from_model(model)
restored = {name: codec2.decompress(view) for name, view in views.items()}
```

> The views are only reconstructable together with the model **as it stands
> after the last `compress()`** — call `dump_model()` once, at the end.
>
> `fit(docs)` must come before the first `compress()`. Pass something that can be
> iterated twice (a list, or an object whose `__iter__` re-reads the files) to
> get both planning passes; a one-shot generator gets only the first. Without
> `fit`, `compress()` learns the plan online.

### Persisting the model

```python
codec.dump_model()                 # -> dict (JSON-serialisable)
codec.dump_model_json(indent=2)    # -> pretty JSON string (omit indent for compact)
pp.ProvPackCodec.from_model(model_dict)
pp.ProvPackCodec.from_model_json(model_json_str)
```

### Whole-directory helpers

For corpus-on-disk workflows the same engine is exposed as functions that mirror
the CLI:

```python
pp.compress_directory(input_dir, out_dir, verify=False)   # -> {"agg": {...}, ...}
pp.decompress_directory(compressed_dir, out_dir)          # -> number of files restored
pp.verify_directory(orig_dir, compressed_dir)             # -> {"lossless": bool, ...}
```

### Public API reference

| Symbol | What it does |
|--------|--------------|
| `compress_document(doc)` / `decompress_document(pkg)` | Self-contained single-document round trip. |
| `ProvPackCodec()` | Stateful codec holding a shared model across many documents. |
| `.fit(docs)` | Optional read-only planning passes (string sharing, volatility, template usage). |
| `.compress(doc)` → view / `.decompress(view)` → doc | In-memory encode / decode. |
| `.dump_model()` / `.dump_model_json(indent=…)` | Serialise the shared model. |
| `ProvPackCodec.from_model(m)` / `.from_model_json(s)` | Rebuild a codec from a saved model. |
| `compress_directory` / `decompress_directory` / `verify_directory` | Corpus-on-disk operations. |
| `canonical(obj)` | Canonical-JSON string (the losslessness comparison key). |

---

## Command-line usage

`prov_pack.py` doubles as a CLI for whole-corpus operations:

```bash
# Compress a corpus directory (mirrors the input tree under out_dir/).
# --verify runs an honest canonical round-trip of every document and can fail.
python prov_pack.py compress \
    --input prov_corpus_light --out out_light --verify

# Reconstruct the originals from a compressed corpus (no access to the originals).
python prov_pack.py decompress \
    --input out_light --out reconstructed_light

# Independently verify a compressed corpus reconstructs the originals exactly.
python prov_pack.py verify \
    --orig prov_corpus_light --compressed out_light
```

A compressed corpus directory contains:

```
out_light/
  compressed_corpus.json        # the model: global strings, templates, inferred volatility
  compressed_graphs/<relpath>   # one compressed view per input document
  benchmarks.csv                # per-graph redundancy stats
  decompressed_sanity.jsonl     # per-document round-trip log (with --verify)
```

---

## Benchmark usage

`benchmark_prov_pack.py` is the reproducible evaluation harness. For each
corpus it reports the percentage reduction vs. the original (the headline), vs.
the minified-JSON reference baseline, runtime, peak memory, and a **two-way
losslessness check** (an in-process round trip *and* an independent full
decompression compared against the originals). It writes `benchmark_results.json`,
LaTeX tables, and (unless skipped) figures.

```bash
# Benchmark a single corpus:
python benchmark_prov_pack.py --corpus prov_corpus_light --output results/

# Benchmark several corpora at once (repeat --corpus):
python benchmark_prov_pack.py \
    --corpus prov_corpus_light --corpus prov_corpus_scaled --output results/

# Auto-discover prov_corpus_{light,scaled,large,full} under a parent directory:
python benchmark_prov_pack.py --corpus-dir . --output results/

# Skip figures (no matplotlib/numpy needed):
python benchmark_prov_pack.py --corpus prov_corpus_light --output results/ --skip-figures

# AgentDojo-PROV (real LLM provenance): all six models + a pooled total row.
# Transcripts (*.transcript.json) and manifest.json are skipped automatically;
# only the PROV graphs are compressed.
python benchmark_prov_pack.py \
    --corpus corpus-prov/prov-deepseek-chat \
    --corpus corpus-prov/prov-gpt-5-nano \
    --corpus corpus-prov/google_gemini-2.5-flash \
    --corpus corpus-prov/meta-llama_llama-3.3-70b-instruct \
    --corpus corpus-prov/qwen_qwen-2.5-72b-instruct \
    --corpus corpus-prov/z-ai_glm-4.6 \
    --pooled-name "AgentDojo-PROV (pooled)" --output results/llm --skip-figures
```

> **Non-PROV sidecars.** A corpus directory may contain files that are valid JSON
> but not PROV-JSON documents. AgentDojo-PROV ships a `*.transcript.json` next to
> every graph plus a `manifest.json` and a `checksums.sha256`; OpenML-CC18 ships a
> `corpus_manifest.json` at the corpus root (all four sizes) and a
> `conformance_report.json` (light corpus). All are excluded from corpus discovery
> by `prov_pack.is_corpus_prov_file()`, used by both the codec and the
> benchmark, so byte counts and the compressed set always agree.
>
> Including one by mistake does not break losslessness — the generic fallback
> round-trips a manifest exactly like any other JSON object — but it does distort
> the measurement, because a one-off manifest has no redundancy to share and
> *expands* under the codec. If you add a corpus, enumerate its non-graph JSON
> files and extend `NON_PROV_BASENAMES`.

Useful flags: `--output DIR` (results/tables/figures destination), `--work-dir
DIR` (intermediate files; default is a temp dir), `--skip-figures`.

**Exit status.** The harness exits **non-zero if any requested corpus fails** —
whether it crashed, was named with `--corpus` but does not exist, or ran but did
not reconstruct exactly. It still writes `benchmark_results.json` (a partial file
is useful for diagnosis) but marks it `"complete": false` and lists what went
wrong under `failed_corpora`, and it refuses to emit a `--pooled-name` row, since
pooling the survivors would understate the corpus while carrying the full
corpus's label. **Check the exit code before using a results file**: a run that
lost a corpus produces a shorter file that otherwise looks entirely normal, which
is how a figure ends up silently missing rows.

> **Windows: keep `--work-dir` short.** Compression mirrors the input tree under
> `<work-dir>/<corpus>_struct/compressed_graphs/`, so the output path is the input's
> relative path plus ~43 characters. The deepest relative path in the OpenML corpora
> is 82 characters (`prov_corpus_full`), which leaves **135 characters** for the
> work-dir before hitting Windows' 260-character `MAX_PATH` — at which point the run
> dies with `FileNotFoundError` partway through, not with a clear error. The default
> temp dir is short enough; a hand-picked nested one may not be. Either pass
> something like `--work-dir C:/ppbench` or enable `LongPathsEnabled`. Not an issue
> on Linux/macOS.

Expected output (v1 light corpus):

```
Mode        Input(MB)  Struct(MB)  Reduction%  vsMinify%  Lossless
Light            2.37       0.244        89.7       87.4       yes
```

The **manuscript** figures are not generated here: they are produced in the
companion manuscript repo by `make_figures.py`, from the `benchmark_results.json`
this harness writes (see [Related repositories](#related-repositories)).

---

## Losslessness guarantee

Reconstruction is **exact** under canonical JSON (`json.dumps(sort_keys=True)`).
`decompress_doc` / `decompress_document` rebuild a document from *(compressed
view + model)* **alone** — they never see the original. Losslessness is checked
two independent ways: an in-process canonical round trip during compression, and
an independent full decompression of the persisted artifact compared against the
originals. Across all benchmarked corpora this reports **0 round-trip failures**.

"Lossless" here means **canonical-JSON** equality (`sort_keys=True`): object
member *order* and insignificant whitespace are not preserved, since they are not
semantically meaningful in PROV-JSON. Every key, value, and structure is.

---

## Compatibility

The codec works on **any W3C PROV-JSON document** — and, more generally, any JSON
**object** — and always round-trips it exactly. Record templates apply to every
section that maps ids to JSON objects: the node sections, the **full set of W3C
PROV-DM relations**, and any extension relation or vendor section of that shape;
the record shapes are inferred from the data, not from a schema table.
Typed literals (`{"$": v, "type": "xsd:…"}`), numbers, bools, null and nested
values are encoded exactly, and **bundles** are compressed recursively. Anything
else (prefix maps, metadata, arbitrary JSON) uses the generic value code: still
lossless, just compressed less aggressively.

> **On the compression *ratio*.** The figures for both corpora come from **one
> codec with one configuration and no per-corpus tuning**: there is no list of
> volatile keys, no corpus flag, and no per-corpus parameter. Which attributes
> are per-record and which are shared is decided from the data and recorded in
> each artifact's model (`compressed_corpus.json` → `volatility`). Other
> PROV-JSON will still compress, but expect a different ratio; correctness
> (losslessness) does not vary.

The unit of work is a PROV-JSON *document*, which per the spec is always a JSON
object; a bare top-level scalar or array is out of scope.

---

## Tests

`test_generic_provjson.py` round-trips spec-style W3C PROV-JSON exercising typed
literals, the full relation set, present-vs-absent and null fields, off-schema
extras, marker-name collisions, and bundles — through **both** API paths — and
includes OpenML and AgentDojo-PROV non-regression checks. Further tests cover each
codec stage on its own: global vs document-local strings, identifier splitting
and hex packing (odd-length, uppercase and embedded runs), inferred volatility,
numbered-id deltas and runs, the value code's edge cases, two-pass vs online
mode, and compressing more documents on a reloaded model. It needs no test framework, and no
corpus on disk:

```bash
python test_generic_provjson.py      # prints PASS/FAIL per test; exit 0 on success
# or, if you have pytest:
pytest test_generic_provjson.py
```

To re-confirm the published numbers and end-to-end losslessness, run the
benchmark on the OpenML *light* corpus (72 graphs; obtain it as described under
[Corpora](#corpora)):

```bash
python benchmark_prov_pack.py --corpus prov_corpus_light --output results/ --skip-figures
```

---

## Citation

This code accompanies an IEEE Transactions on Artificial Intelligence manuscript
on PROV-JSON provenance graph compression. Please cite the paper if you use
PROV-PACK in your work. To cite the software itself, see `CITATION.cff` (the
archived version is on Zenodo — the DOI badge at the top of this file).
