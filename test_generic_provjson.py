#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Generic W3C PROV-JSON round-trip tests for the PROV-PACK codec.

These exercise the parts of spec-compliant PROV-JSON that the OpenML-CC18 corpus
the codec was originally tuned on does NOT contain, and which the three coverage
extensions added:

  1. The full set of W3C PROV-DM relation types (not just the 7 OpenML uses) is
     columnarised -- e.g. wasStartedBy / specializationOf / alternateOf / hadMember.
  2. Typed-literal field values  {"$": v, "type": "xsd:..."}  (and numbers, bools,
     JSON null, nested objects) are columnar-safe, not just plain strings.
  3. Bundles (named nested documents under the top-level `bundle` key) are
     compressed recursively through the same shared tables.

Every test asserts EXACT (canonical-JSON) round-trip through BOTH public API
paths -- the self-contained `compress_document` and the shared-model
`ProvPackCodec` -- and several also assert that the intended transform
actually fired (a marker is present) rather than silently falling back to the
generic encoding. Two further tests re-check real corpora so the extensions
cannot have regressed either path: an OpenML-CC18 document (the tuned path) and a
sample of real AgentDojo-PROV LLM-agent documents (the untuned path); both are
skipped gracefully if the corpus is not present. A sidecar-exclusion test guards
that AgentDojo transcripts/manifests are never swept into corpus compression.

Run directly (no test framework needed):   python test_generic_provjson.py
Or under pytest:                            pytest test_generic_provjson.py
"""
import glob
import json
import os
import subprocess
import sys

import prov_pack as pp


# The AgentDojo-PROV per-model corpora live under corpus-prov/ (six LLM models,
# 2,944 PROV graphs each). The real-corpus tests below discover them here and
# skip gracefully if the corpus is not present.
AGENTDOJO_ROOTS = (
    "corpus-prov/prov-deepseek-chat",
    "corpus-prov/prov-gpt-5-nano",
    "corpus-prov/google_gemini-2.5-flash",
    "corpus-prov/meta-llama_llama-3.3-70b-instruct",
    "corpus-prov/qwen_qwen-2.5-72b-instruct",
    "corpus-prov/z-ai_glm-4.6",
)


# ---------------------------------------------------------------------------
# A spec-style W3C PROV-JSON document exercising every tricky feature at once.
# ---------------------------------------------------------------------------

def build_w3c_doc():
    return {
        "prefix": {
            "ex": "http://example.org/",
            "xsd": "http://www.w3.org/2001/XMLSchema#",
        },
        "entity": {
            # typed-literal value + a volatile attr (prov:label) -> residual split
            "ex:report1": {"prov:type": "ex:Report", "prov:label": "Report v1",
                           "prov:value": {"$": "42", "type": "xsd:integer"}},
            "ex:report2": {"prov:type": "ex:Report"},
            "ex:collection1": {"prov:type": "prov:Collection"},
        },
        "activity": {
            "ex:edit1": {
                "prov:startTime": {"$": "2011-11-16T16:05:00", "type": "xsd:dateTime"},
                "prov:endTime":   {"$": "2011-11-16T16:06:00", "type": "xsd:dateTime"},
            },
            "ex:edit2": {},
        },
        "agent": {
            "ex:bob": {"prov:type": {"$": "prov:Person", "type": "prov:QUALIFIED_NAME"}},
        },

        # --- relations the ORIGINAL 7-entry schema covered ---
        "used": {
            # string fields (bare-int columns) + a typed-literal time (list column)
            "_:u1": {"prov:activity": "ex:edit1", "prov:entity": "ex:report1",
                     "prov:time": {"$": "2011-11-16T16:05:30", "type": "xsd:dateTime"}},
            # same relation, some schema fields ABSENT (null columns) -> must stay distinct
            "_:u2": {"prov:activity": "ex:edit2", "prov:entity": "ex:report2"},
            # a schema field explicitly null  -> must reconstruct as null, NOT as absent
            "_:u3": {"prov:activity": "ex:edit1", "prov:entity": "ex:report2",
                     "prov:role": None},
        },
        "wasGeneratedBy": {
            "_:g1": {"prov:entity": "ex:report2", "prov:activity": "ex:edit1",
                     # off-schema extra (preserved verbatim) + a numeric off-schema value
                     "ex:confidence": 0.97, "ex:ordinal": 3, "ex:flag": True},
        },
        "wasAssociatedWith": {
            "_:a1": {"prov:activity": "ex:edit1", "prov:agent": "ex:bob"},
        },

        # --- relations only the EXTENDED schema covers (extension 1) ---
        "wasStartedBy": {"_:s1": {"prov:activity": "ex:edit1", "prov:trigger": "ex:report1",
                                  "prov:time": {"$": "2011-11-16T16:05:00", "type": "xsd:dateTime"}}},
        "wasEndedBy":   {"_:e1": {"prov:activity": "ex:edit1", "prov:trigger": "ex:report2"}},
        "wasInvalidatedBy": {"_:i1": {"prov:entity": "ex:report1", "prov:activity": "ex:edit2"}},
        "wasInfluencedBy":  {"_:wi1": {"prov:influencee": "ex:report2", "prov:influencer": "ex:report1"}},
        "specializationOf": {"_:sp1": {"prov:specificEntity": "ex:report2",
                                       "prov:generalEntity": "ex:report1"}},
        "alternateOf":  {"_:al1": {"prov:alternate1": "ex:report1", "prov:alternate2": "ex:report2"}},
        "hadMember":    {"_:hm1": {"prov:collection": "ex:collection1", "prov:entity": "ex:report1"}},

        # --- a relation type NOT in any schema -> generic fallback (still lossless) ---
        "hadDictionaryMember": {"_:dm1": {"prov:dictionary": "ex:collection1",
                                          "prov:key": "k", "prov:entity": "ex:report1"}},

        # --- a bundle (nested document) (extension 3) ---
        "bundle": {
            "ex:bundle1": {
                "entity": {"ex:e3": {"prov:type": "ex:Thing",
                                     "prov:value": {"$": "3.14", "type": "xsd:double"}}},
                "activity": {"ex:run1": {}},
                "used": {"_:bu1": {"prov:activity": "ex:run1", "prov:entity": "ex:e3",
                                   "prov:time": {"$": "2012-01-01T00:00:00", "type": "xsd:dateTime"}}},
                "specializationOf": {"_:bsp1": {"prov:specificEntity": "ex:e3",
                                                "prov:generalEntity": "ex:report1"}},
                "wasDerivedFrom": {"_:bd1": {"prov:generatedEntity": "ex:e3",
                                             "prov:usedEntity": "ex:report1"}},
            },
            "ex:bundle2": {
                "entity": {"ex:e4": {"prov:type": "ex:Thing"}},
            },
        },
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _roundtrip_self_contained(doc):
    """Through compress_document / decompress_document, forced through JSON."""
    pkg = pp.compress_document(doc)
    pkg = json.loads(json.dumps(pkg, ensure_ascii=False))   # prove it serialises
    return pp.decompress_document(pkg)


def _roundtrip_shared_model(docs):
    """Through a shared ProvPackCodec; returns {name: restored_doc}. The model
    and every view are forced through JSON so we test the serialised forms."""
    codec = pp.ProvPackCodec()
    views = {name: json.loads(json.dumps(codec.compress(d))) for name, d in docs.items()}
    codec2 = pp.ProvPackCodec.from_model_json(codec.dump_model_json())
    return {name: codec2.decompress(v) for name, v in views.items()}


def _section_markers(doc):
    """Map each section -> which transform encoded it, via a fresh codec.
    Bundle members' sections appear as "bundle/<bundle id>/<section>"."""
    codec = pp.ProvPackCodec()
    view = codec.compress(doc)
    return view, codec.section_kinds(view)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_self_contained_roundtrip():
    doc = build_w3c_doc()
    restored = _roundtrip_self_contained(doc)
    assert pp.canonical(restored) == pp.canonical(doc), "self-contained round trip changed the doc"


def test_shared_model_roundtrip():
    doc = build_w3c_doc()
    # three identical copies must all reconstruct against the one shared model
    restored = _roundtrip_shared_model({"d1": doc, "d2": doc, "d3": doc})
    for name, r in restored.items():
        assert pp.canonical(r) == pp.canonical(doc), f"shared-model round trip changed {name}"


def test_extended_relations_are_columnar():
    """Extension 1: relations beyond the original 7 are columnarised."""
    _view, markers = _section_markers(build_w3c_doc())
    for rel in ("wasStartedBy", "wasEndedBy", "wasInvalidatedBy", "wasInfluencedBy",
                "specializationOf", "alternateOf", "hadMember"):
        assert markers[rel] == "edge", f"{rel} should be columnar, got {markers[rel]}"


def test_typed_literals_are_columnar():
    """Extension 2: a section whose schema field is a typed literal still goes
    columnar (previously this forced the whole section to the generic fallback)."""
    _view, markers = _section_markers(build_w3c_doc())
    assert markers["used"] == "edge", f"`used` (typed prov:time) should be columnar, got {markers['used']}"
    assert markers["wasStartedBy"] == "edge"


def test_null_field_vs_absent_field():
    """A schema field present-but-null must round-trip as null and stay distinct
    from the same field being absent on another edge."""
    doc = build_w3c_doc()
    restored = _roundtrip_self_contained(doc)
    u = restored["used"]
    assert "prov:role" in u["_:u3"] and u["_:u3"]["prov:role"] is None, "present-null field lost"
    assert "prov:role" not in u["_:u1"], "absent field leaked in"
    assert "prov:role" not in u["_:u2"], "absent field leaked in"


def test_offschema_typed_extras_preserved():
    """Off-schema fields (numbers, bools) are preserved verbatim in the extras."""
    doc = build_w3c_doc()
    restored = _roundtrip_self_contained(doc)
    g = restored["wasGeneratedBy"]["_:g1"]
    assert g["ex:confidence"] == 0.97 and g["ex:ordinal"] == 3 and g["ex:flag"] is True


def test_unknown_relation_is_templated_and_roundtrips():
    """A relation type in NO schema is still template-encoded (record shapes are
    inferred from the data, not from REL_SCHEMA) and stays lossless."""
    doc = build_w3c_doc()
    _view, markers = _section_markers(doc)
    assert markers["hadDictionaryMember"] == "edge"
    restored = _roundtrip_self_contained(doc)
    assert pp.canonical(restored["hadDictionaryMember"]) == pp.canonical(doc["hadDictionaryMember"])


def test_bundles_are_recursed():
    """The bundle section is encoded with the bundle marker, and the nested
    documents are themselves template-encoded."""
    _view, markers = _section_markers(build_w3c_doc())
    assert markers["bundle"] == "bundle", f"bundle should use BUNDLE_MARKER, got {markers['bundle']}"
    assert markers["bundle/ex:bundle1/entity"] == "node", "nested entity not templated"
    assert markers["bundle/ex:bundle1/used"] == "edge", "nested edge not templated"
    assert markers["bundle/ex:bundle1/specializationOf"] == "edge", "nested extended relation not templated"


def test_bundle_roundtrip_exact():
    doc = build_w3c_doc()
    restored = _roundtrip_self_contained(doc)
    assert pp.canonical(restored["bundle"]) == pp.canonical(doc["bundle"])


def test_empty_and_degenerate_objects():
    """Empty / minimal / oddly-shaped PROV-JSON *documents* (always JSON objects,
    per the spec) must round-trip -- including objects whose only key collides
    with the codec's internal markers/leaf sentinel."""
    docs = [
        {},
        {"prefix": {}},
        {"entity": {}},
        {"bundle": {}},
        {"$": 5},          # top-level key equal to the string-leaf sentinel
        {"$": "x"},
        {"_n": "x"},       # top-level key equal to the node marker
        {"used": [1, 2, 3]},   # a section name whose value isn't an edge dict
    ]
    for doc in docs:
        restored = _roundtrip_self_contained(doc)
        assert pp.canonical(restored) == pp.canonical(doc), f"degenerate object changed: {doc!r}"


def test_top_level_string_rejected():
    """A bare top-level JSON string is not a PROV-JSON document and its encoding
    would be ambiguous with the object document {"$": id} -- it must raise
    ValueError rather than silently corrupt."""
    for bad in ("hello", ""):
        try:
            pp.compress_document(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"top-level string {bad!r} should raise ValueError")
    # Other non-object top-levels are out of spec but unambiguous: still exact.
    for ok in (42, 3.5, True, None, [1, "a", {"k": "v"}], []):
        restored = _roundtrip_self_contained(ok)
        assert pp.canonical(restored) == pp.canonical(ok), f"non-object {ok!r} changed"


def test_marker_named_keys_do_not_collide():
    """Original object keys that happen to equal the codec's internal markers
    ($, #5, _n, _e, _b) must survive (they are interned like any other key)."""
    doc = {"entity": {"ex:x": {"$": "dollar", "#5": "hash", "_n": "node",
                               "_e": "edge", "_b": "bundle", "prov:type": "ex:T"}}}
    restored = _roundtrip_self_contained(doc)
    assert pp.canonical(restored) == pp.canonical(doc), "marker-named keys collided"


def test_non_prov_sidecars_excluded():
    """Both corpora ship non-PROV sidecars next to the graphs; the shared discovery
    predicate must skip them so the codec and the benchmark agree on exactly which
    files are compressed.

    AgentDojo-PROV ships transcripts, a manifest and a checksums file. OpenML-CC18
    ships `corpus_manifest.json` (every size) and `conformance_report.json` (light).
    The OpenML pair was missed originally: the sidecars were compressed as if they
    were PROV documents, which inflated the document count (74 for a 72-task suite)
    and *lowered* the reported reduction, because a one-off manifest has no
    redundancy to share and expands under the codec."""
    assert pp.is_corpus_prov_file("x/prov/benign/task.json") is True
    assert pp.is_corpus_prov_file("x/prov/benign/task.transcript.json") is False
    assert pp.is_corpus_prov_file("x/manifest.json") is False
    assert pp.is_corpus_prov_file("x/checksums.sha256") is False
    # OpenML-CC18 sidecars
    assert pp.is_corpus_prov_file("x/corpus_manifest.json") is False
    assert pp.is_corpus_prov_file("x/conformance_report.json") is False
    assert pp.is_corpus_prov_file("x/conformance_report_full.json") is False   # OpenML-to-PROV v1.1
    assert pp.is_corpus_prov_file("x/._prov_abc.json") is False                # macOS AppleDouble
    # A graph whose name merely *contains* a sidecar name must still be kept.
    assert pp.is_corpus_prov_file("x/task_1/my_corpus_manifest.json") is True
    assert pp.is_corpus_prov_file("x/task_1/prov_manifest.json") is True

    # And discovery on a real AgentDojo tree (if present) yields no sidecars.
    roots = [g for g in AGENTDOJO_ROOTS if glob.glob(g + "/prov/**/*.json", recursive=True)]
    if not roots:
        print("  (AgentDojo sidecar discovery check skipped: no corpus present)")
    else:
        found = pp.find_json_files_recursive(roots[0])
        assert found, "expected to discover AgentDojo PROV graphs"
        assert not any(p.endswith(".transcript.json") or p.endswith("manifest.json")
                       for p in found), \
            "a non-PROV sidecar leaked into corpus discovery"

    # Same on a real OpenML tree: 72 CC18 tasks means 72 discovered graphs, not 74.
    if not os.path.isdir("prov_corpus_light"):
        print("  (OpenML sidecar discovery check skipped: no corpus present)")
        return
    found = pp.find_json_files_recursive("prov_corpus_light")
    assert found, "expected to discover OpenML PROV graphs"
    leaked = [p for p in found
              if os.path.basename(p) in ("corpus_manifest.json", "conformance_report.json")]
    assert not leaked, f"OpenML sidecar leaked into corpus discovery: {leaked}"


def test_agentdojo_corpus_doc_not_regressed():
    """Real AgentDojo-PROV (LLM-agent) documents must round-trip exactly through
    both API paths -- the untuned codec is lossless on this corpus."""
    samples = []
    for g in AGENTDOJO_ROOTS:
        per_model = sorted(p for p in glob.glob(g + "/prov/**/*.json", recursive=True)
                           if pp.is_corpus_prov_file(p))
        samples += per_model[:15]       # a handful per model catches regressions
    if not samples:
        print("  (skipped: no AgentDojo-PROV corpus present)")
        return
    docs = {}
    for p in samples:
        doc = json.load(open(p, encoding="utf-8"))
        assert pp.canonical(_roundtrip_self_contained(doc)) == pp.canonical(doc), \
            f"AgentDojo doc changed (self-contained): {p}"
        docs[p] = doc
    restored = _roundtrip_shared_model(docs)   # cross-document shared model
    for p, d in docs.items():
        assert pp.canonical(restored[p]) == pp.canonical(d), \
            f"AgentDojo doc changed (shared model): {p}"
    print(f"  (AgentDojo regression: {len(samples)} docs across {len({s.split('/')[1] for s in samples})} model(s))")


def test_openml_corpus_doc_not_regressed():
    """A real OpenML PROV-JSON doc (the tuned path) must still round-trip exactly."""
    candidates = glob.glob("prov_corpus_light/**/*.json", recursive=True)
    sample = next((p for p in candidates
                   if '"entity"' in open(p, encoding="utf-8").read()), None)
    if sample is None:
        print("  (skipped: no OpenML corpus doc with an entity section found)")
        return
    doc = json.load(open(sample, encoding="utf-8"))
    assert pp.canonical(_roundtrip_self_contained(doc)) == pp.canonical(doc)
    restored = _roundtrip_shared_model({"d": doc})
    assert pp.canonical(restored["d"]) == pp.canonical(doc)
    print(f"  (regression doc: {sample})")


# ---------------------------------------------------------------------------
# PROV-PACK stages, one at a time
# ---------------------------------------------------------------------------

def _corpus_roundtrip(docs, fit=True):
    """Shared-model round trip of a list of docs through serialised JSON; the
    decoder is rebuilt from the model alone. Returns (views, model, restored)."""
    codec = pp.ProvPackCodec()
    if fit:
        codec.fit(docs)
    views = [json.loads(json.dumps(codec.compress(d), ensure_ascii=False)) for d in docs]
    model_json = codec.dump_model_json()
    dec = pp.ProvPackCodec.from_model_json(model_json)
    restored = [dec.decompress(v) for v in views]
    for d, r in zip(docs, restored):
        assert pp.canonical(r) == pp.canonical(d), f"round trip changed a doc (fit={fit})"
    return views, json.loads(model_json), restored


def _synthetic_corpus(n=12):
    """Small corpus with shared and per-document values, typed literals,
    numbered and random-looking ids, hex digests and nested values."""
    docs = []
    for i in range(n):
        run = "%032x" % (0x9e3779b97f4a7c15 * (i + 1) % (1 << 128))
        docs.append({
            "prefix": {"ex": "http://example.org/", "xsd": "http://www.w3.org/2001/XMLSchema#"},
            "entity": {
                f"ex:data/{run}_fold{k}": {
                    "prov:type": {"$": "ex:Dataset", "type": "prov:QUALIFIED_NAME"},
                    "ex:kind": "split" if k % 2 else "fold",
                    "ex:uid": f"uid-{i}-{k}",
                    "ex:sha256": ("%064x" % (i * 1000003 + k * 7919 + 12345)),
                    "ex:size": 1000 + i * 10 + k,
                    "ex:score": 0.5 + i / 100.0,
                    "ex:flags": [True, None, 1.0, 1, "x"],
                } for k in range(1, 5)
            },
            "activity": {f"ex:run/{run}": {"prov:startTime": f"2026-01-0{1 + i % 9}T00:00:0{i % 10}Z",
                                           "ex:cfg": {"depth": i % 3, "name": "tree"}}},
            "used": {f"_:u{k}": {"prov:activity": f"ex:run/{run}",
                                 "prov:entity": f"ex:data/{run}_fold{k}",
                                 "prov:role": "input"} for k in range(1, 5)},
            "wasDerivedFrom": {f"_:d.{run[:8]}{k:02d}": {"prov:generatedEntity": f"ex:data/{run}_fold{k}",
                                                        "prov:usedEntity": "ex:raw",
                                                        "ex:rule": "r@1"} for k in range(1, 4)},
        })
    return docs


def test_two_pass_and_online_roundtrip():
    """Both encoding modes (with fit() and without) are lossless and decode
    from the serialised model alone."""
    docs = _synthetic_corpus()
    _corpus_roundtrip(docs, fit=True)
    _corpus_roundtrip(docs, fit=False)


def test_local_vs_global_strings():
    """A string used by several documents is global (in the model); a string
    used by one document only stays in that document's local table."""
    docs = _synthetic_corpus()
    views, model, _ = _corpus_roundtrip(docs, fit=True)
    assert "ex:raw" in model["dict"] and "input" in model["dict"]
    assert "uid-3-2" not in model["dict"], "a one-document string leaked into the global dict"
    local_literals = {e for v in views for e in v[0] if isinstance(e, str)}
    assert "uid-3-2" in local_literals


def test_identifier_split_and_hex_packing():
    """Long ids sharing a prefix are stored as [ref(prefix), ref(suffix)], hex
    runs as base64url, and both reconstruct exactly -- including odd-length,
    uppercase, short and embedded hex runs."""
    docs = _synthetic_corpus()
    odd = {"entity": {"ex:e1": {"ex:h": "a" * 33, "ex:H": "ABCDEF" * 8, "ex:short": "abcdef0123",
                                "ex:mid": "sha256-" + "0f" * 32 + "-tail", "ex:two": "00" * 16 + ":" + "ff" * 20}}}
    views, _m, _ = _corpus_roundtrip(docs + [odd], fit=True)
    entries = [e for v in views for e in v[0]]
    assert any(isinstance(e, list) and all(isinstance(p, int) for p in e) for e in entries), "no split id"
    assert any(isinstance(e, list) and any(isinstance(p, dict) and "h" in p for p in e) for e in entries), \
        "no hex run packed"
    assert pp._hex_pieces("ABCDEF" * 8) is None, "uppercase hex must not be packed"
    for s in ("a" * 33, "0f" * 32, "x" + "ab" * 20 + "y", "ab" * 16 + "-" + "cd" * 17):
        pieces = pp._hex_pieces(s)
        rebuilt = "".join(p if isinstance(p, str) else pp._unhex(p["h"]) for p in pieces)
        assert rebuilt == s, f"hex pieces changed {s!r}"


def test_volatility_is_inferred_and_recorded():
    """Per-document values (ex:uid, ex:sha256, references) are inferred volatile;
    values shared across documents (ex:kind, prov:role, ex:rule) are folded into
    templates. The inferred set is recorded in the model."""
    docs = _synthetic_corpus(40)
    _views, model, _ = _corpus_roundtrip(docs, fit=True)
    vol = set(model["volatility"]["volatile_keys"])
    for k in ("ex:uid", "ex:sha256", "prov:entity", "prov:generatedEntity"):
        assert k in vol, f"{k} should be inferred volatile"
    for k in ("ex:kind", "prov:role", "ex:rule", "prov:usedEntity", "prov:type"):
        assert k not in vol, f"{k} should be stable (templated)"
    assert model["volatility"]["mode"] == "two-pass"


def test_record_id_runs_and_numbered_ids():
    """Ids <prefix><decimal> are stored as prefix + deltas; leading zeros, mixed
    prefixes, huge numbers and non-monotone orders still round-trip."""
    cases = [
        {f"_:u{k}": {"prov:entity": "ex:a"} for k in range(1, 40)},
        {"_:u01": {"prov:entity": "ex:a"}, "_:u1": {"prov:entity": "ex:b"}, "_:u2": {"prov:entity": "ex:c"}},
        {"_:u7": {"prov:entity": "ex:a"}, "_:v8": {"prov:entity": "ex:b"}},
        {"x99999999999999": {"prov:entity": "ex:a"}, "x3": {"prov:entity": "ex:b"}, "x0": {}},
        {"9": {"a": 1}, "10": {"a": 2}, "8": {"a": 3}, "": {"a": 4}},
    ]
    for sec in cases:
        doc = {"used": sec}
        assert pp.canonical(_roundtrip_self_contained(doc)) == pp.canonical(doc), f"ids changed: {list(sec)}"
        _corpus_roundtrip([doc, doc], fit=True)
    import random
    rng = random.Random(7)
    for _ in range(200):
        xs = [rng.randint(-5, 30) for _ in range(rng.randint(0, 25))]
        assert pp._runs_dec(pp._runs_enc(xs)) == xs
        if xs:
            assert pp._deltas_dec(pp._deltas_enc(xs)) == xs


def test_value_code_edge_cases():
    """The type-directed value code keeps int vs float vs bool vs null vs
    string distinct, including strings that look like numbers or markers."""
    vals = [0, -1, 1, 10 ** 30, -10 ** 30, 1.0, -0.0, 1e-300, 2.5, True, False, None,
            "", "-1", "12", "$", "_n", "#3", "é中\U0001F600", [], {}, [[]], [{}],
            {"$": "1", "type": "xsd:int"}, {"-1": 1, "0": [1, "1"]}, [1, "1", 1.0, True]]
    doc = {"entity": {f"ex:v{i}": {"ex:val": v, "ex:same": v} for i, v in enumerate(vals)},
           "ex:meta": {"list": vals, "nested": {"a": {"b": vals}}}}
    assert pp.canonical(_roundtrip_self_contained(doc)) == pp.canonical(doc)
    for fit in (True, False):
        _corpus_roundtrip([doc, doc, {"ex:meta": vals}], fit=fit)


def test_reloaded_model_keeps_compressing():
    """A codec rebuilt from a model decodes old views and can compress new
    documents; old views still decode against the grown model."""
    docs = _synthetic_corpus(6)
    codec = pp.ProvPackCodec().fit(docs[:4])
    views = [codec.compress(d) for d in docs[:4]]
    codec2 = pp.ProvPackCodec.from_model_json(codec.dump_model_json())
    views += [codec2.compress(d) for d in docs[4:]]
    dec = pp.ProvPackCodec.from_model_json(codec2.dump_model_json())
    for d, v in zip(docs, views):
        assert pp.canonical(dec.decompress(json.loads(json.dumps(v)))) == pp.canonical(d)


def test_output_is_independent_of_hash_seed():
    """The same corpus gives the same model and views in every process: the
    numbering of templates must not follow Python's per-process string
    hashing, which changes the iteration order of sets from run to run."""
    child = ("import hashlib, json, sys; sys.path.insert(0, sys.argv[1]); "
             "import prov_pack as pp, test_generic_provjson as t; "
             "docs = t._synthetic_corpus(8); codec = pp.ProvPackCodec().fit(docs); "
             "views = [codec.compress(d) for d in docs]; "
             "print(hashlib.sha256(json.dumps([views, codec.dump_model_json()]).encode()).hexdigest())")
    here = os.path.dirname(os.path.abspath(__file__))
    seen = set()
    for seed in ("0", "1", "2", "3", "4"):
        out = subprocess.check_output([sys.executable, "-c", child, here],
                                      env=dict(os.environ, PYTHONHASHSEED=seed), text=True)
        seen.add(out.strip())
    assert len(seen) == 1, f"{len(seen)} different outputs over five hash seeds"


# ---------------------------------------------------------------------------
# Standalone runner (no pytest required)
# ---------------------------------------------------------------------------

def _run_all():
    tests = [v for k, v in sorted(globals().items())
             if k.startswith("test_") and callable(v)]
    failures = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failures += 1
            print(f"FAIL  {t.__name__}: {e}")
        except Exception as e:  # pragma: no cover - surfaces unexpected errors
            failures += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    return failures


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
