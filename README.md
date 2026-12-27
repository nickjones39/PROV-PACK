# PROV-PACK

Lossless structural compression for W3C [PROV-JSON](https://www.w3.org/submissions/prov-json/) provenance corpora.

PROV-PACK learns what the documents of a corpus share and stores each one as a compact *view*, plus one shared *model*.
Both are plain JSON. Every document is rebuilt exactly:

```python
canonical(decompress(compress(doc))) == canonical(doc)
```

`canonical` is JSON with sorted keys and no insignificant whitespace. A rebuilt file can therefore differ from the
original only in ways that do not change the parsed JSON, such as key order and whitespace.

The codec has one configuration and nothing in it is specific to a corpus. It needs Python 3.8 or later and only the
standard library. The method and its evaluation are described in the paper (see [Citation](#citation)).

## Command line

```bash
python prov_pack.py compress   --input corpus_dir --out packed_dir [--verify]
python prov_pack.py decompress --input packed_dir --out restored_dir
python prov_pack.py verify     --orig corpus_dir --compressed packed_dir
```

`packed_dir` holds the model (`compressed_corpus.json`) and one view per input document (`compressed_graphs/`).

## Library

One self-contained document:

```python
import json
import prov_pack as pp

doc = json.load(open("graph.prov.json"))
package = pp.compress_document(doc)
assert pp.canonical(pp.decompress_document(package)) == pp.canonical(doc)
```

Many documents sharing one model:

```python
codec = pp.ProvPackCodec()
codec.fit(docs)                              # optional planning passes; docs is a list
views = [codec.compress(d) for d in docs]
model = codec.dump_model_json()              # call once, after the last compress()

codec = pp.ProvPackCodec.from_model_json(model)
restored = [codec.decompress(v) for v in views]
```

`compress_directory`, `decompress_directory` and `verify_directory` do the same for directories on disk.

## Tests

```bash
python test_generic_provjson.py
```

The tests need no corpus and no test framework.

## Reproducing the paper

The corpora are released separately:

| Corpus | Source | Location |
|---|---|---|
| AgentPROV `agentdojo-upstream-head` v0.1.0 | [10.5281/zenodo.23794646](https://doi.org/10.5281/zenodo.23794646) | `$AGENTDOJO_CORPUS` |
| openml-to-prov corpora v1.1 | [10.5281/zenodo.23385491](https://doi.org/10.5281/zenodo.23385491) | `$OPENML_PROV_CORPORA` |

The scripts in `audit/` write their results to `results/`. Run them in this order:

```bash
python audit/run_benchmarks.py        # reductions, round-trip checks, memory
python audit/run_compress_timing.py   # compression and decompression times
python audit/run_audit.py             # digest check and injection-trace query
python audit/run_direct_query.py      # the same query on the compressed views
python audit/run_trace_evidence.py    # which kinds of relation the traced paths rest on
python audit/run_dict_baseline.py     # per-document zstd with trained dictionaries
```

These scripts need Python 3.14 or later, for the standard library's `compression.zstd`, and `run_benchmarks.py` needs
macOS. Sizes and reductions are the same on any machine; times and memory are not.

`benchmark_prov_pack.py` is the harness that `run_benchmarks.py` drives. It also runs on its own, on any directory of
PROV-JSON documents:

```bash
python benchmark_prov_pack.py --corpus corpus_dir --output results/ --skip-figures
```

## Citation

This code accompanies the paper *PROV-PACK: Lossless and Queryable Compression of LLM-Agent Provenance for
Prompt-Injection Auditing*. Please cite the paper if you use PROV-PACK. `CITATION.cff` describes the software.

## Licence

MIT. See `LICENSE`.
