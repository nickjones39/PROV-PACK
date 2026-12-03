#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PROV-PACK -- LOSSLESS structural compression for PROV-JSON corpora.

PROV-PACK removes the structural redundancy of machine-generated W3C PROV-JSON
graphs (repeated identifiers and attribute values, structurally identical
records, verbosely repeated keys) and writes the result as plain, transparent
JSON. No general-purpose entropy coder (gzip/zstd/xz/...) is used anywhere.

Reconstruction is exact under CANONICAL JSON (`json.dumps(sort_keys=True,
separators=(',',':'), ensure_ascii=False)`): JSON object member order and
insignificant whitespace are not semantically meaningful in PROV-JSON and are
not preserved; every key, value and structure is. `decompress_doc` rebuilds a
document from (its compressed view + the serialized model) ALONE.

-----------------------------------------------------------------------------
THE TRANSFORMS (each one is exactly invertible; see "Why it is lossless")
-----------------------------------------------------------------------------
 1. STRING ATOMS, GLOBAL OR DOCUMENT-LOCAL.  Every JSON string -- identifiers,
    references, attribute values and object keys -- becomes an integer
    reference. A string used by two or more documents of the corpus is stored
    once in the corpus-wide dictionary (the model); a string used by only one
    document is stored once in that document's own local table. References are
    small ints: a local index j >= 0, or -1-g for global id g. Global ids are
    assigned in descending order of corpus frequency, so frequent strings get
    the shortest references.

 2. IDENTIFIER SPLITTING AND HEX PACKING (inside local tables).  A long local
    string whose prefix (up to its last '/', '.', ':' or '#') or suffix is an
    atom shared with other strings is stored as the concatenation
    [ref(prefix), ref(suffix)] (e.g. `e:model/` + `<run>_fold1`). Runs of 32+
    lowercase hex digits are stored as unpadded base64url (`{"h": ...}`), 2/3 of
    the length. Both only change how a string is spelled in the table.

 3. RECORD TEMPLATES WITH DATA-DRIVEN VOLATILITY.  Every record section (node
    sections, relation sections, and any other section that maps ids to JSON
    objects) is encoded with templates. A record is split into its stable part
    (attributes whose values recur across documents) and its volatile part
    (attributes whose values are mostly document-specific). The template --
    the stable attributes WITH their values, plus the sorted list of volatile
    keys -- is interned once in the corpus-wide registry; each record stores
    only a template reference and the bare values of its volatile keys, in the
    template's key order. Records are grouped by template (member order is not
    significant), so a section is (ids, [template, count]*, values).

    Which attribute keys are volatile is INFERRED FROM THE DATA, never listed:
    per attribute key, the codec measures the share of occurrences whose value
    was already seen in an earlier document. A key is volatile if that share is
    below `VOLATILITY_THRESHOLD`. The inferred set is recorded in the model.

    In two-pass mode a template census counts how many documents use each full
    template. Templates used by 2+ documents get the short ids; a record whose
    full template would serve one document only is given a LEAN template that
    keeps just the near-constant stable keys (at most `LEAN_MAX_DISTINCT`
    distinct values corpus-wide), the rest becoming values. Object sections that
    recur verbatim in 2+ documents (e.g. a `prefix` map) are stored as
    templates too.

 4. COMPACT VALUE AND ID ENCODING.  Values are written with an unambiguous
    type-directed code (string -> int reference, integer -> its decimal text,
    float/bool/null -> itself, array -> array, object -> {ref(key): value},
    typed literal {"$": v, "type": t} -> {"t<ref(t)>": ref(v)}).
    Record-id lists use runs for consecutive references, and ids of the form
    <prefix><decimal> are stored as the prefix plus run-length-coded deltas.

Bundles (named nested documents under the top-level `bundle` key) are encoded
recursively, sharing the document's local tables and the corpus-wide model.
Anything else (prefix maps, metadata, any JSON value) is encoded with the value
code of (4), so ANY JSON object round-trips exactly; the transforms only affect
how much is saved.

-----------------------------------------------------------------------------
WHY IT IS LOSSLESS
-----------------------------------------------------------------------------
 * References: every reference resolves to exactly one stored string (global
   table or this view's local table); the sign separates the two tables.
 * Local-table entries are either a literal string or a list of pieces whose
   concatenation is the string; a piece is a literal, a base64url hex run (only
   produced for runs of lowercase hex of even length, whose `.hex()` decoding
   is exactly the original), or a reference to another entry or a global atom.
   A referenced entry is always a strictly shorter string (a split part), so
   resolution terminates.
 * Templates: the stable and volatile key sets are disjoint and their union is
   the record, so {**stable, **zip(volatile_keys, values)} is the record. The
   split only decides where an attribute is stored, never what is stored, so
   decoding does not depend on the inferred volatility at all.
 * Value code: the JSON shapes map to disjoint encoded shapes (int / str /
   literal / list / object with decimal keys / single "t<ref>"-keyed object for
   a typed literal), so the decoder never guesses. Integer
   text is produced by `str(int)` and read back by `int()`; floats keep their
   JSON repr.
 * Ids: runs and <prefix><decimal> deltas reproduce the exact id strings
   (decimals are only taken when `str(int(d)) == d`, i.e. no leading zeros).
 * Sections: record order inside a section and member order are not
   significant under canonical JSON; grouping only reorders. A section stored as
   a template is rebuilt from the template's stable part, which is that object.

-----------------------------------------------------------------------------
TWO PASSES (recommended) OR ONE
-----------------------------------------------------------------------------
`run_corpus` (and `ProvPackCodec.fit`) makes read-only passes over the corpus
first -- one to learn string document frequencies and attribute volatility, one
(when the corpus can be iterated again) to count template usage -- and then
encodes with that plan frozen. Without `fit`, `compress()`
works online: strings start out local and move to the global dictionary when a
later document reuses them, and volatility is inferred from the documents seen
so far. Both modes produce views that decode the same way.

Outputs of run_corpus (out_dir/):
    compressed_corpus.json        # the model: global strings, templates, inferred volatility
    compressed_graphs/<relpath>   # per-document compressed view (mirrors input tree)
    benchmarks.csv                # per-graph node/edge/template stats
    decompressed_sanity.jsonl     # if --verify: honest per-doc canonical round-trip

-----------------------------------------------------------------------------
LIBRARY / API USAGE
-----------------------------------------------------------------------------
    import prov_pack as pp

    # (a) One self-contained document (round-trips on its own):
    package = pp.compress_document(prov_json_dict)   # JSON-serialisable
    restored = pp.decompress_document(package)        # == prov_json_dict (canonically)

    # (b) Many documents sharing one model (deduplicates across the corpus):
    codec = pp.ProvPackCodec()
    codec.fit(docs.values())                          # optional first pass (recommended)
    views = {name: codec.compress(doc) for name, doc in docs.items()}
    model = codec.dump_model()                        # the shared tables
    #   ... persist `views` + `model`, then later ...
    codec2 = pp.ProvPackCodec.from_model(model)
    docs2 = {name: codec2.decompress(view) for name, view in views.items()}

CLI:
    compress   --input DIR --out OUTDIR [--verify]
    decompress --input OUTDIR --out RECONSTRUCTED_DIR
    verify     --orig DIR --compressed OUTDIR
"""
import argparse
import base64
import glob
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

__version__ = "2.0.0"
FORMAT = "prov-pack-2"

__all__ = [
    "__version__", "FORMAT",
    # High-level codec (stateful, shared model across documents)
    "ProvPackCodec",
    # One-shot, self-contained single-document helpers
    "compress_document", "decompress_document",
    # Directory / corpus helpers
    "compress_directory", "decompress_directory", "verify_directory",
    "run_corpus", "decompress_corpus", "verify_corpus",
    # Low-level building blocks
    "compress_doc", "decompress_doc", "canonical",
    "StringDict", "TemplateRegistry", "SupernodeRegistry",
    # Constants
    "NODE_SECTIONS", "REL_SCHEMA", "VOLATILITY_THRESHOLD",
]

_SEP = (',', ':')


# =============================================================================
# Canonicalization helper
# =============================================================================

def canonical(obj: Any) -> str:
    """Canonical JSON string: the definition of losslessness used throughout."""
    return json.dumps(obj, sort_keys=True, separators=_SEP, ensure_ascii=False)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=_SEP, ensure_ascii=False)


# =============================================================================
# Configuration (ONE configuration for every corpus; nothing here names a
# corpus-specific key, value or file)
# =============================================================================

# Node sections (records keyed by node id) -- W3C PROV-JSON member names. Only
# used to label sections (`_n` vs `_e`) and for statistics; every section that
# maps ids to JSON objects is template-encoded the same way.
NODE_SECTIONS = ("entity", "activity", "agent")

# W3C PROV-DM relation types and their fields. Used for statistics (edge
# counts) only: the encoder infers each record's shape from the data.
REL_SCHEMA: Dict[str, List[str]] = {
    "used":              ["prov:activity", "prov:entity", "prov:role", "prov:time"],
    "wasGeneratedBy":    ["prov:entity", "prov:activity", "prov:role", "prov:time"],
    "wasAssociatedWith": ["prov:activity", "prov:agent", "prov:plan", "prov:role"],
    "wasInformedBy":     ["prov:informed", "prov:informant"],
    "wasAttributedTo":   ["prov:entity", "prov:agent", "prov:role"],
    "wasDerivedFrom":    ["prov:generatedEntity", "prov:usedEntity",
                          "prov:activity", "prov:generation", "prov:usage"],
    "actedOnBehalfOf":   ["prov:delegate", "prov:responsible", "prov:activity"],
    "wasStartedBy":      ["prov:activity", "prov:trigger", "prov:starter", "prov:time"],
    "wasEndedBy":        ["prov:activity", "prov:trigger", "prov:ender", "prov:time"],
    "wasInvalidatedBy":  ["prov:entity", "prov:activity", "prov:role", "prov:time"],
    "wasInfluencedBy":   ["prov:influencee", "prov:influencer"],
    "specializationOf":  ["prov:specificEntity", "prov:generalEntity"],
    "alternateOf":       ["prov:alternate1", "prov:alternate2"],
    "hadMember":         ["prov:collection", "prov:entity"],
    "mentionOf":         ["prov:specificEntity", "prov:generalEntity", "prov:bundle"],
}

# An attribute key is VOLATILE (stored per record) when fewer than this share
# of its occurrences carry a value already seen in an earlier document;
# otherwise its values are folded into the shared template.
VOLATILITY_THRESHOLD = 0.95

# Lean templates. A full template (all stable attributes with their values)
# that only ONE document of the corpus would use costs more than it saves. In
# two-pass mode such records fall back to a lean template that keeps only the
# stable keys with at most this many distinct values corpus-wide (near-
# constant keys such as types and rule names); the other values become cells.
LEAN_MAX_DISTINCT = 64
_DISTINCT_TRACK = 4096   # distinct values tracked per key (bounded memory)

# Identifier splitting: strings at least this long may be split after their
# last separator character.
SPLIT_SEPARATORS = "/.:#"
MIN_SPLIT_LEN = 12

# Hex runs at least this long (lowercase) are packed as base64url.
_HEXRUN = re.compile(r"[0-9a-f]{32,}")

# Ablation switches for the evaluation only (all True in the reported codec).
# They select whether a stage runs; none of them is corpus-specific.
_STAGES = {"local": True, "split": True, "hex": True, "group": True, "idruns": True,
           "typed": True, "frame": True, "inline": True, "tplrank": True,
           "lean": True}

# View markers. Underscore-prefixed, so they never collide with an encoded
# object key (always the decimal text of a reference).
NODE_MARKER = "_n"    # node section:      {"_n": [ids, runs, values]}
EDGE_MARKER = "_e"    # any other record section, same layout
BUNDLE_MARKER = "_b"  # bundle section:    {"_b": [bundle_id_refs, bodies]}
VALUE_MARKER = "_v"   # a top-level section whose value is a JSON array: {"_v": [...]}
TEMPLATE_MARKER = "_t"  # an object section shared by 2+ documents: {"_t": local template index}
# A record section is the bare list [ids, runs, values]; any other section value
# is the value code itself (never a list, which is why arrays are wrapped).


# =============================================================================
# Low-level helpers
# =============================================================================

def _split(s: str) -> Optional[Tuple[str, str]]:
    """Split a long identifier after its last separator (not counting a
    trailing one): 'e:model/abc_fold1' -> ('e:model/', 'abc_fold1')."""
    n = len(s)
    if n < MIN_SPLIT_LEN:
        return None
    i = max(s.rfind(c, 0, n - 1) for c in SPLIT_SEPARATORS)
    if i <= 0:
        return None
    return s[:i + 1], s[i + 1:]


def _hex_pieces(s: str) -> Optional[List[Any]]:
    """Pieces of `s` with every lowercase hex run (>= 32 chars, even length)
    replaced by {"h": base64url}. None if `s` has no such run."""
    out: List[Any] = []
    pos = 0
    for m in _HEXRUN.finditer(s):
        a, b = m.span()
        if (b - a) % 2:
            b -= 1
        if pos < a:
            out.append(s[pos:a])
        out.append({"h": base64.urlsafe_b64encode(bytes.fromhex(s[a:b])).decode("ascii").rstrip("=")})
        pos = b
    if not out:
        return None
    if pos < len(s):
        out.append(s[pos:])
    return out


def _literal_pieces(s: str) -> List[Any]:
    """`s` as literal pieces of a local-table entry (hex runs packed)."""
    if _STAGES["hex"]:
        hp = _hex_pieces(s)
        if hp is not None:
            return hp
    return [s] if s else []


def _unhex(b: str) -> str:
    return base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).hex()


def _split_num(s: str) -> Optional[Tuple[str, int]]:
    """'_:u17' -> ('_:u', 17); None unless the trailing digits are canonical."""
    j = len(s)
    while j > 0 and "0" <= s[j - 1] <= "9":
        j -= 1
    d = s[j:]
    if not d or (len(d) > 1 and d[0] == "0") or len(d) > 15:
        return None
    return s[:j], int(d)


def _id_pattern(rids: List[str]) -> Optional[Tuple[str, List[int]]]:
    """If every id is <P><decimal> with one shared P, return (P, numbers)."""
    if len(rids) < 2:
        return None
    P = None
    ns: List[int] = []
    for r in rids:
        sp = _split_num(r)
        if sp is None or (P is not None and sp[0] != P):
            return None
        P = sp[0]
        ns.append(sp[1])
    return P, ns


def _is_records(val: Any) -> bool:
    return isinstance(val, dict) and len(val) > 0 and all(isinstance(r, dict) for r in val.values())


def _is_bundle(key: str, val: Any) -> bool:
    return key == "bundle" and isinstance(val, dict) and len(val) > 0 and \
        all(isinstance(b, dict) for b in val.values())


def venc(v: Any, ref: Callable[[str], int], sort: bool = False) -> Any:
    """Type-directed value code (inverse: `vdec`).

      str        -> int  (a reference)
      int        -> str  (its decimal text)
      float/bool/null -> itself
      list       -> [venc(x) ...]
      dict       -> {str(ref(key)): venc(value)}   (keys sorted when `sort`)
      typed literal {"$": str, "type": str} (exactly these two keys)
                 -> {"t" + str(ref(type)): ref(lexical)}
    Encoded object keys are always decimal text, so a "t"-prefixed key is
    unambiguous.
    """
    if isinstance(v, str):
        return ref(v)
    if v is True or v is False or v is None or isinstance(v, float):
        return v
    if isinstance(v, int):
        return str(v)
    if isinstance(v, list):
        return [venc(x, ref, sort) for x in v]
    if isinstance(v, dict):
        if len(v) == 2 and _STAGES["typed"]:
            lit = v.get("$")
            typ = v.get("type")
            if isinstance(lit, str) and isinstance(typ, str):
                return {"t" + str(ref(typ)): ref(lit)}
        items = sorted(v.items(), key=lambda kv: kv[0]) if sort else v.items()
        return {str(ref(k)): venc(x, ref, sort) for k, x in items}
    raise TypeError(f"not a JSON value: {type(v).__name__}")


def vdec(x: Any, R: Callable[[int], str]) -> Any:
    """Inverse of `venc`, given a reference resolver `R`."""
    if x is True or x is False or x is None:
        return x
    if isinstance(x, int):
        return R(x)
    if isinstance(x, str):
        return int(x)
    if isinstance(x, list):
        return [vdec(y, R) for y in x]
    if isinstance(x, dict):
        if len(x) == 1:
            k = next(iter(x))
            if k[0] == "t":
                return {"$": R(x[k]), "type": R(int(k[1:]))}
        return {R(int(k)): vdec(y, R) for k, y in x.items()}
    return x


def _runs_enc(refs: List[int]) -> List[Any]:
    """[3,4,5,6,9] -> [[3,4],9]: [a, n] stands for a, a+1, ..., a+n-1."""
    out: List[Any] = []
    i, n = 0, len(refs)
    while i < n:
        j = i + 1
        while j < n and refs[j] == refs[j - 1] + 1 and refs[i] >= 0:
            j += 1
        if j - i >= 3:
            out.append([refs[i], j - i])
        else:
            out.extend(refs[i:j])
        i = j
    return out


def _runs_dec(xs: List[Any]) -> List[int]:
    out: List[int] = []
    for x in xs:
        if isinstance(x, list):
            out.extend(range(x[0], x[0] + x[1]))
        else:
            out.append(x)
    return out


def _deltas_enc(ns: List[int]) -> List[Any]:
    """Numbers -> first value then deltas, with [d, n] for n repeats of d."""
    ds = [ns[0]] + [ns[i] - ns[i - 1] for i in range(1, len(ns))]
    out: List[Any] = [ds[0]]
    i, n = 1, len(ds)
    while i < n:
        j = i + 1
        while j < n and ds[j] == ds[i]:
            j += 1
        if j - i >= 3:
            out.append([ds[i], j - i])
        else:
            out.extend(ds[i:j])
        i = j
    return out


def _deltas_dec(xs: List[Any]) -> List[int]:
    ds: List[int] = []
    for x in xs:
        if isinstance(x, list):
            ds.extend([x[0]] * x[1])
        else:
            ds.append(x)
    out: List[int] = []
    acc = 0
    for i, d in enumerate(ds):
        acc = d if i == 0 else acc + d
        out.append(acc)
    return out


# =============================================================================
# Model: global string dictionary, template registry, volatility statistics
# =============================================================================

class StringDict:
    """Corpus-wide intern table: string -> global id (its index)."""

    def __init__(self) -> None:
        self._index: Dict[str, int] = {}
        self.table: List[str] = []

    def intern(self, s: str) -> int:
        i = self._index.get(s)
        if i is None:
            i = len(self.table)
            self._index[s] = i
            self.table.append(s)
        return i


class TemplateRegistry:
    """Corpus-wide table of record templates.

    A template is [stable attributes, sorted volatile keys], encoded with
    GLOBAL references only and with object keys sorted, so equal templates
    have equal encoded text. The registry is keyed by that compact text (no
    second canonical copy is kept) and stores it as the template itself.
    """

    def __init__(self, D: StringDict) -> None:
        self._D = D
        self._index: Dict[str, int] = {}
        self.texts: List[str] = []

    def text_if_known(self, stable: Dict[str, Any], vkeys: List[str]) -> Optional[str]:
        """The template's text if every string in it is already global, else
        None (such a template contains a one-document string, so it can only
        ever be used by one document)."""
        Di = self._D._index

        def g(x: str) -> int:
            i = Di.get(x)
            if i is None:
                raise KeyError
            return i
        try:
            return _dumps([venc(stable, g, sort=True), [g(k) for k in vkeys]])
        except KeyError:
            return None

    def intern(self, stable: Dict[str, Any], vkeys: List[str]) -> int:
        g = self._D.intern
        txt = _dumps([venc(stable, g, sort=True), [g(k) for k in vkeys]])
        i = self._index.get(txt)
        if i is None:
            i = len(self.texts)
            self._index[txt] = i
            self.texts.append(txt)
        return i

    @property
    def templates(self) -> List[Any]:
        return [json.loads(t) for t in self.texts]


# Backwards-compatible name for the template registry.
SupernodeRegistry = TemplateRegistry


class _Model:
    """Everything shared across documents (encoder side)."""

    def __init__(self) -> None:
        self.D = StringDict()
        self.reg = TemplateRegistry(self.D)
        self.keystats: Dict[str, List[Any]] = {}  # key -> [occurrences, seen-before, distinct values]
        self.seen_values: Set[str] = set()         # canonical non-string values of earlier docs
        self.seen: Set[str] = set()                # online mode: local strings of earlier docs
        self.planned = False                       # True after fit(): plan frozen
        self.reusable: Set[str] = set()            # fit(): split parts shared by 2+ strings
        self.common: Optional[Set[str]] = None      # fit() census: full templates used by 2+ docs
        self.lowcard: Set[str] = set()              # fit(): stable keys kept in lean templates
        self.volatile: Set[str] = set()
        self.threshold = VOLATILITY_THRESHOLD

    def infer_volatile(self) -> Set[str]:
        th = self.threshold
        return {k for k, (o, s, d) in self.keystats.items() if s < th * o}

    def infer_lowcard(self) -> Set[str]:
        """Stable keys with few distinct values (kept in lean templates)."""
        cap = LEAN_MAX_DISTINCT
        return {k for k, (o, s, d) in self.keystats.items()
                if k not in self.volatile and d is not None and len(d) <= cap}

    def observe(self, doc: Any, seen_str: Callable[[str], bool]) -> List[str]:
        """Add a document's record attributes to the volatility statistics.
        `seen_str(v)` says whether string v occurred in an earlier document.
        Returns the new canonical non-string values (added after the doc)."""
        ks = self.keystats
        seen_values = self.seen_values
        cap = _DISTINCT_TRACK
        new: List[str] = []

        def walk(d: Dict[str, Any]) -> None:
            for key, val in d.items():
                if _is_bundle(key, val):
                    for nested in val.values():
                        walk(nested)
                elif _is_records(val):
                    for rec in val.values():
                        for k, v in rec.items():
                            e = ks.get(k)
                            if e is None:
                                e = ks[k] = [0, 0, set()]
                            e[0] += 1
                            if isinstance(v, str):
                                c = v
                                if seen_str(v):
                                    e[1] += 1
                            else:
                                c = _value_key(v)
                                if c in seen_values:
                                    e[1] += 1
                                else:
                                    new.append(c)
                            d = e[2]
                            if d is not None and c not in d:
                                if len(d) >= cap:
                                    e[2] = None
                                else:
                                    d.add(c)
        if isinstance(doc, dict):
            walk(doc)
        return new


def _value_key(v: Any) -> str:
    """Identity of a non-string value for the volatility statistics: its
    canonical text, or a 128-bit BLAKE2b digest of it when long (bounded
    memory; deterministic). Always starts with a NUL, so it never equals a
    string value."""
    c = canonical(v)
    if len(c) > 48:
        c = hashlib.blake2b(c.encode("utf-8"), digest_size=16).hexdigest()
    return "\x00" + c


def _count_strings(doc: Any, c: Counter) -> None:
    """Count the strings an encoding of `doc` references (mirrors _DocEncoder)."""
    def val(o: Any) -> None:
        if isinstance(o, str):
            c[o] += 1
        elif isinstance(o, dict):
            for k, v in o.items():
                c[k] += 1
                val(v)
        elif isinstance(o, list):
            for v in o:
                val(v)

    def body(d: Dict[str, Any]) -> None:
        for key, v in d.items():
            c[key] += 1
            if _is_bundle(key, v):
                for bid, nested in v.items():
                    c[bid] += 1
                    body(nested)
            elif _is_records(v):
                pat = _id_pattern(list(v)) if _STAGES["idruns"] else None
                if pat is not None:
                    c[pat[0]] += 1
                else:
                    for rid in v:
                        c[rid] += 1
                for rec in v.values():
                    val(rec)
            else:
                val(v)

    if isinstance(doc, dict):
        body(doc)
    else:
        val(doc)


# =============================================================================
# Per-document encoder / decoder
# =============================================================================

class _DocEncoder:
    """Encodes one document (and its bundles) against the shared model."""

    def __init__(self, M: _Model) -> None:
        self.M = M
        self.L: List[Any] = []      # local table entries
        self.Ls: List[str] = []     # the strings they spell
        self.Li: Dict[str, int] = {}
        self.TT: List[int] = []     # global template ids used by this document
        self.TTi: Dict[int, int] = {}
        self.vol = M.volatile
        self.n_nodes = 0
        self.n_records = 0

    # --- references ---------------------------------------------------------

    def ref(self, s: str) -> int:
        M = self.M
        Di = M.D._index
        g = Di.get(s)
        if g is not None:
            return -1 - g
        if not _STAGES["local"]:
            return -1 - M.D.intern(s)
        j = self.Li.get(s)
        if j is not None:
            return j
        if not M.planned and s in M.seen:          # online: reused by a later doc
            M.seen.discard(s)
            return -1 - M.D.intern(s)
        # Reserve this string's index first, so the ids of a section get
        # consecutive indices even when their parts become entries too.
        j = len(self.L)
        self.L.append(s)
        self.Ls.append(s)
        self.Li[s] = j
        entry: Any = s
        if _STAGES["split"]:
            sp = _split(s)
            if sp is not None:
                Li = self.Li
                if M.planned:
                    share = [p in Di or p in Li or p in M.reusable for p in sp]
                else:
                    share = [p in Di or p in Li or p in M.seen for p in sp]
                if share[0] or share[1]:
                    entry = []
                    for p, sh in zip(sp, share):
                        if sh or not _STAGES["inline"] or not M.planned:
                            entry.append(self.ref(p))
                        else:
                            entry.extend(_literal_pieces(p))
        if entry is s and _STAGES["hex"]:
            hp = _hex_pieces(s)
            if hp is not None:
                entry = hp
        self.L[j] = entry
        return j

    def tloc(self, tid: int) -> int:
        j = self.TTi.get(tid)
        if j is None:
            j = len(self.TT)
            self.TTi[tid] = j
            self.TT.append(tid)
        return j

    # --- sections -------------------------------------------------------------

    def ids(self, rids: List[str]) -> Any:
        if _STAGES["idruns"]:
            pat = _id_pattern(rids)
            if pat is not None:
                return {"p": self.ref(pat[0]), "d": _deltas_enc(pat[1])}
            return _runs_enc([self.ref(r) for r in rids])
        return [self.ref(r) for r in rids]

    def records(self, sec: Dict[str, Dict[str, Any]]) -> List[Any]:
        vol = self.vol
        reg = self.M.reg
        rows: List[Tuple[int, str, Dict[str, Any], List[str]]] = []
        for rid, rec in sec.items():
            stable: Dict[str, Any] = {}
            vkeys: List[str] = []
            for k, v in rec.items():
                if k in vol:
                    vkeys.append(k)
                else:
                    stable[k] = v
            vkeys.sort()
            common = self.M.common
            if common is not None and stable:
                txt = reg.text_if_known(stable, vkeys)
                if txt is None or txt not in common:      # one-document template: go lean
                    lc = self.M.lowcard
                    lean = {k: v for k, v in stable.items() if k in lc}
                    if len(lean) < len(stable):
                        vkeys = sorted(vkeys + [k for k in stable if k not in lc])
                        stable = lean
            rows.append((self.tloc(reg.intern(stable, vkeys)), rid, rec, vkeys))
        natural = None
        if _STAGES["group"]:
            # Stable grouping by template: record order is not significant.
            if _STAGES["idruns"] and _id_pattern([r[1] for r in rows]) is not None:
                natural = list(rows)
            first: Dict[int, int] = {}
            for r in rows:
                first.setdefault(r[0], len(first))
            rows.sort(key=lambda r: first[r[0]])
        out = self._section(rows)
        if natural is not None and natural != rows:
            # Numbered ids: the document order may give shorter id deltas than
            # grouping gives runs; keep the shorter (both decode identically).
            alt = self._section(natural)
            if len(_dumps(alt)) < len(_dumps(out)):
                out = alt
        self.n_records += len(rows)
        return out

    def _section(self, rows: List[Tuple[int, str, Dict[str, Any], List[str]]]) -> List[Any]:
        runs: List[int] = []
        for r in rows:
            if runs and runs[-2] == r[0]:
                runs[-1] += 1
            else:
                runs += [r[0], 1]
        if _STAGES["frame"]:
            runs.pop()          # the last group's size follows from the id count
        ids = self.ids([r[1] for r in rows])
        ref = self.ref
        cells: List[Any] = []
        for _tl, _rid, rec, vkeys in rows:
            for k in vkeys:
                cells.append(venc(rec[k], ref))
        return [ids, runs, cells]

    def body(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, val in doc.items():
            kr = str(self.ref(key))
            if _is_bundle(key, val):
                bids = [self.ref(b) for b in val]
                out[kr] = {BUNDLE_MARKER: [bids, [self.body(nd) for nd in val.values()]]}
            elif _is_records(val):
                if key in NODE_SECTIONS:
                    self.n_nodes += len(val)
                if _STAGES["frame"]:
                    out[kr] = self.records(val)           # a bare list marks a record section
                else:
                    out[kr] = {(NODE_MARKER if key in NODE_SECTIONS else EDGE_MARKER): self.records(val)}
            elif isinstance(val, list) and _STAGES["frame"]:
                out[kr] = {VALUE_MARKER: venc(val, self.ref)}
            elif isinstance(val, dict) and val and self.M.common is not None and \
                    self.M.reg.text_if_known(val, []) in self.M.common:
                out[kr] = {TEMPLATE_MARKER: self.tloc(self.M.reg.intern(val, []))}
            else:
                out[kr] = venc(val, self.ref)
        return out


def compress_doc(raw_doc: Any, M: "_Model") -> Tuple[Any, Set[int], int, int]:
    """Compress one parsed document against model `M`.

    Returns (view, used_template_ids, n_nodes, n_records). The view is
    [local_table, template_ids, body] for a JSON object, and
    [local_table, template_ids, value, 0] for any other top-level JSON value.

    Raises ValueError for a bare top-level JSON string (not a PROV-JSON
    document; kept out of scope for parity with the original codec).
    """
    if isinstance(raw_doc, str):
        raise ValueError(
            "compress_doc: a bare top-level JSON string is not a PROV-JSON "
            "document; wrap it in an object.")
    new_values: List[str] = []
    if not M.planned:
        Di = M.D._index
        seen = M.seen
        new_values = M.observe(raw_doc, lambda v: v in Di or v in seen)
        M.volatile = M.infer_volatile()
    E = _DocEncoder(M)
    if isinstance(raw_doc, dict):
        view = [E.L, E.TT, E.body(raw_doc)]
    else:
        view = [E.L, E.TT, venc(raw_doc, E.ref), 0]
    if not M.planned:
        Di = M.D._index
        for s in E.Ls:
            if s not in Di:
                M.seen.add(s)
        M.seen_values.update(new_values)
    return view, set(E.TT), E.n_nodes, E.n_records


def _decode_templates(texts_or_objs: Iterable[Any], T: List[str]) -> List[Tuple[Dict[str, Any], List[str]]]:
    R = T.__getitem__
    out = []
    for t in texts_or_objs:
        if isinstance(t, str):
            t = json.loads(t)
        stable, vkeys = t
        out.append((vdec(stable, R), [T[k] for k in vkeys]))
    return out


def _decode_local(entries: List[Any], T: List[str]) -> List[Optional[str]]:
    """Resolve a view's local table. A piece may reference any other entry;
    the referenced string is always strictly shorter (a split part), so the
    references form no cycle."""
    L: List[Optional[str]] = [e if isinstance(e, str) else None for e in entries]

    def resolve(j: int) -> str:
        x = L[j]
        if x is None:
            parts = []
            for p in entries[j]:
                if isinstance(p, str):
                    parts.append(p)
                elif isinstance(p, dict):
                    parts.append(_unhex(p["h"]))
                else:
                    parts.append(resolve(p) if p >= 0 else T[-1 - p])
            x = L[j] = "".join(parts)
        return x
    for j in range(len(L)):
        if L[j] is None:
            resolve(j)
    return L


def decompress_doc(view: Any, ctx: Dict[str, Any]) -> Any:
    """Reconstruct a document from its view and the decoded model.

    `ctx` = {"T": global string table, "templates": decoded templates}.
    This is the REAL decompressor: it has no access to the original."""
    T: List[str] = ctx["T"]
    templates = ctx["templates"]
    L = _decode_local(view[0], T)
    TT: List[int] = view[1]

    def R(r: int) -> str:
        return L[r] if r >= 0 else T[-1 - r]

    if len(view) == 4:
        return vdec(view[2], R)

    def ids_dec(x: Any) -> List[str]:
        if isinstance(x, dict):
            P = R(x["p"])
            return [P + str(n) for n in _deltas_dec(x["d"])]
        return [R(r) for r in _runs_dec(x)]

    def body(b: Dict[str, Any]) -> Dict[str, Any]:
        doc: Dict[str, Any] = {}
        for kr, val in b.items():
            key = R(int(kr))
            if isinstance(val, dict) and len(val) == 1 and BUNDLE_MARKER in val:
                bids, bodies = val[BUNDLE_MARKER]
                doc[key] = {R(bi): body(bb) for bi, bb in zip(bids, bodies)}
            elif isinstance(val, list) or (isinstance(val, dict) and len(val) == 1 and
                                           (NODE_MARKER in val or EDGE_MARKER in val)):
                if isinstance(val, dict):
                    val = val[NODE_MARKER] if NODE_MARKER in val else val[EDGE_MARKER]
                ids, runs, cells = val
                ids = ids_dec(ids)
                if len(runs) % 2:
                    runs = runs + [len(ids) - sum(runs[1::2])]
                sec: Dict[str, Any] = {}
                p = 0
                ci = 0
                for t in range(0, len(runs), 2):
                    stable, vkeys = templates[TT[runs[t]]]
                    for _ in range(runs[t + 1]):
                        rec = dict(stable)
                        for k in vkeys:
                            rec[k] = vdec(cells[ci], R)
                            ci += 1
                        sec[ids[p]] = rec
                        p += 1
                doc[key] = sec
            elif isinstance(val, dict) and len(val) == 1 and VALUE_MARKER in val:
                doc[key] = vdec(val[VALUE_MARKER], R)
            elif isinstance(val, dict) and len(val) == 1 and TEMPLATE_MARKER in val:
                doc[key] = dict(templates[TT[val[TEMPLATE_MARKER]]][0])
            else:
                doc[key] = vdec(val, R)
        return doc

    return body(view[2])


def count_edges(raw: Any) -> int:
    """Count relation records (W3C relation types), recursing into bundles."""
    if not isinstance(raw, dict):
        return 0
    n = 0
    for rel in REL_SCHEMA:
        v = raw.get(rel)
        if isinstance(v, (list, dict)):
            n += len(v)
    bundles = raw.get("bundle")
    if isinstance(bundles, dict):
        for nested in bundles.values():
            n += count_edges(nested)
    return n


# =============================================================================
# Filesystem helpers
# =============================================================================

# Sidecar files that live inside a corpus tree but are NOT PROV-JSON documents
# and must be skipped during corpus discovery:
#   AgentDojo-PROV : `manifest.json`, `checksums.sha256`, `<name>.transcript.json`
#   OpenML-CC18    : `corpus_manifest.json`, `conformance_report.json`, and (v1.1)
#                    `conformance_report_full.json`
# Getting this wrong is not a correctness bug (any JSON object round-trips) but
# it pollutes the measurement: one-off manifests have nothing to share.
NON_PROV_BASENAMES = {
    "manifest.json",           # AgentDojo-PROV per-model index
    "checksums.sha256",        # AgentDojo-PROV integrity file
    "corpus_manifest.json",    # OpenML-CC18 corpus root manifest
    "conformance_report.json", # OpenML-CC18 PROV conformance summary
    "conformance_report_full.json",  # OpenML-to-PROV v1.1 full conformance report (light, full)
}
NON_PROV_SUFFIXES = (".transcript.json",)


def is_corpus_prov_file(path: str) -> bool:
    """True unless `path` is a known non-PROV sidecar or macOS AppleDouble junk."""
    base = os.path.basename(path)
    if base in NON_PROV_BASENAMES or base.startswith("._"):
        return False
    return not base.endswith(NON_PROV_SUFFIXES)


def find_json_files_recursive(root_dir: str) -> List[str]:
    """Recursively find all PROV-JSON documents, skipping non-PROV sidecars."""
    files: List[str] = []
    for pattern in ('**/*.json', '**/*.prov.json'):
        files.extend(glob.glob(os.path.join(root_dir, pattern), recursive=True))
    return sorted(p for p in set(files) if is_corpus_prov_file(p))


def _model_ctx(model: Dict[str, Any]) -> Dict[str, Any]:
    T = model["dict"]
    return {"T": T, "templates": _decode_templates(model["templates"], T)}


def _load_global_tables(compressed_dir: str) -> Dict[str, Any]:
    with open(os.path.join(compressed_dir, "compressed_corpus.json"), "r", encoding="utf-8") as f:
        model = json.load(f)
    if model.get("format") != FORMAT:
        raise ValueError(f"not a {FORMAT} artifact (format={model.get('format')!r})")
    return _model_ctx(model)


# =============================================================================
# Decompression of a whole compressed corpus
# =============================================================================

def decompress_corpus(compressed_dir: str, out_dir: str) -> int:
    """Reconstruct every document of a compressed corpus directory into
    `out_dir` (mirroring the original tree). Returns the number of files."""
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)
    ctx = _load_global_tables(compressed_dir)
    cg_dir = os.path.join(compressed_dir, "compressed_graphs")
    n = 0
    for vf in find_json_files_recursive(cg_dir):
        with open(vf, "r", encoding="utf-8") as f:
            view = json.load(f)
        doc = decompress_doc(view, ctx)
        outp = os.path.join(out_dir, os.path.relpath(vf, cg_dir))
        os.makedirs(os.path.dirname(outp), exist_ok=True)
        with open(outp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, sort_keys=True, indent=2)
        n += 1
    return n


# =============================================================================
# The stateful codec
# =============================================================================

class ProvPackCodec:
    """Stateful, lossless PROV-JSON codec for in-process / programmatic use.

    The codec owns the corpus-wide model (global strings, templates and
    volatility statistics). Compressing documents grows that model, so a
    decoder needs the FINAL model plus each document's view::

        codec = ProvPackCodec()
        codec.fit(docs)                       # optional first pass (recommended)
        views = [codec.compress(d) for d in docs]
        model = codec.dump_model()            # persist this alongside `views`

        codec2 = ProvPackCodec.from_model(model)
        docs2 = [codec2.decompress(v) for v in views]

    `fit(docs)` reads the corpus once (read-only) to learn which strings are
    shared between documents, their frequencies, and which attribute keys are
    volatile; that plan is then frozen for every later `compress()`. Without
    `fit`, `compress()` learns the same things online.
    """

    def __init__(self) -> None:
        self._M = _Model()
        self._decode_ctx: Optional[Dict[str, Any]] = None

    # --- first pass ---------------------------------------------------------

    def fit(self, docs: Iterable[Any]) -> "ProvPackCodec":
        """First pass over the corpus; freezes the encoding plan. Call once,
        before any `compress()`. `docs` may be a generator (it is read once)."""
        M = self._M
        if M.D.table or M.reg.texts:
            raise RuntimeError("fit() must be called before compress()")
        # df packs (first document index << 24) | document count.
        SHIFT, MASK = 24, (1 << 24) - 1
        occ: Counter = Counter()
        df: Dict[str, int] = {}
        for di, doc in enumerate(docs):
            new_values = M.observe(doc, df.__contains__)
            M.seen_values.update(new_values)
            c: Counter = Counter()
            _count_strings(doc, c)
            occ.update(c)
            for s in c:
                v = df.get(s)
                df[s] = (di << SHIFT) | 1 if v is None else v + 1
        # Parts of document-local strings that the splitter may share: count, per
        # part, the documents and the local strings that contain it.
        part_df: Dict[str, int] = {}
        if _STAGES["split"] and _STAGES["local"]:
            part_occ: Counter = Counter()
            last: Dict[str, int] = {}
            for s, v in df.items():
                if v & MASK != 1:
                    continue
                doc_i = v >> SHIFT
                stack = [s]
                while stack:
                    sp = _split(stack.pop())
                    if sp is None:
                        continue
                    for p in sp:
                        part_occ[p] += 1
                        if last.get(p) != doc_i:
                            last[p] = doc_i
                            part_df[p] = part_df.get(p, 0) + 1
                        stack.append(p)
            del last
            M.reusable = {p for p, n in part_occ.items() if n >= 2}
            for p, n in part_occ.items():
                occ[p] += n
            del part_occ
        if _STAGES["local"]:
            shared = [s for s, v in df.items() if (v & MASK) + part_df.get(s, 0) >= 2]
            shared += [p for p, n in part_df.items() if n >= 2 and p not in df]
        else:
            shared = list(df) + [p for p in part_df if p not in df]
        shared.sort(key=lambda s: -occ[s])    # frequent strings get the short ids
        del df, occ, part_df
        for s in shared:
            M.D.intern(s)
        del shared
        M.volatile = M.infer_volatile()
        M.seen_values = set()
        M.planned = True
        if _STAGES["tplrank"] and iter(docs) is not docs:
            self._rank_templates(docs)
        self._decode_ctx = None
        return self

    def _rank_templates(self, docs: Iterable[Any]) -> None:
        """Template census (a second read-only pass, only when `docs` can be
        iterated again): count, under the frozen plan, how many documents use
        each full template. Templates used by 2+ documents are registered now,
        most-used first (short ids), ties in the order of their text so that the
        same corpus always gives the same model and views; records whose full
        template would serve a single document are encoded with a lean template
        instead."""
        M = self._M
        reg = M.reg
        vol = M.volatile
        df: Dict[str, int] = {}
        for doc in docs:
            seen_here: Set[str] = set()
            stack = [doc] if isinstance(doc, dict) else []
            while stack:
                d = stack.pop()
                for key, val in d.items():
                    if _is_bundle(key, val):
                        stack.extend(val.values())
                    elif isinstance(val, dict) and val and not _is_records(val):
                        txt = reg.text_if_known(val, [])
                        if txt is not None:
                            seen_here.add(txt)
                    elif _is_records(val):
                        for rec in val.values():
                            stable = {}
                            vkeys = []
                            for k, v in rec.items():
                                if k in vol:
                                    vkeys.append(k)
                                else:
                                    stable[k] = v
                            vkeys.sort()
                            txt = reg.text_if_known(stable, vkeys)
                            if txt is not None:
                                seen_here.add(txt)
            for t in seen_here:
                df[t] = df.get(t, 0) + 1
        common = sorted((t for t, n in df.items() if n >= 2), key=lambda t: (-df[t], t))
        del df
        for t in common:
            reg._index[t] = len(reg.texts)
            reg.texts.append(t)
        M.common = set(common) if _STAGES["lean"] else None
        if M.common is not None:
            M.lowcard = M.infer_lowcard()

    # --- encoding (mutates the shared model) --------------------------------

    def compress(self, doc: Any) -> Any:
        """Compress one parsed PROV-JSON document into its view. The view is
        reconstructable with the model as it stands AFTER the last compress()
        -- call `dump_model()` once at the end."""
        view, _u, _n, _r = compress_doc(doc, self._M)
        self._decode_ctx = None
        return view

    # --- model serialization ------------------------------------------------

    def _model_head(self) -> Dict[str, Any]:
        M = self._M
        return {
            "format": FORMAT,
            "version": __version__,
            "dict": M.D.table,
            "volatility": {"threshold": M.threshold,
                           "mode": "two-pass" if M.planned else "online",
                           "volatile_keys": sorted(M.volatile)},
        }

    def dump_model(self) -> Dict[str, Any]:
        """The shared model as a JSON-serialisable dict."""
        m = self._model_head()
        m["templates"] = self._M.reg.templates
        return m

    def dump_model_json(self, *, indent: Optional[int] = None) -> str:
        """`dump_model()` as a compact (or pretty, if `indent`) JSON string.
        The compact form is assembled without materialising the templates."""
        if indent is not None:
            return json.dumps(self.dump_model(), ensure_ascii=False, indent=indent)
        head = _dumps(self._model_head())
        return head[:-1] + ',"templates":[' + ",".join(self._M.reg.texts) + "]}"

    @classmethod
    def from_model(cls, model: Dict[str, Any]) -> "ProvPackCodec":
        """Rebuild a codec from a `dump_model()` payload. It can decompress
        views produced against that model and keep compressing on top of it
        (with the recorded volatility frozen)."""
        if model.get("format") != FORMAT:
            raise ValueError(f"not a {FORMAT} model (format={model.get('format')!r})")
        codec = cls()
        M = codec._M
        table: List[str] = list(model["dict"])
        M.D.table = table
        M.D._index = {s: i for i, s in enumerate(table)}
        texts = [_dumps(t) for t in model["templates"]]
        M.reg.texts = texts
        M.reg._index = {t: i for i, t in enumerate(texts)}
        vol = model.get("volatility", {})
        M.threshold = vol.get("threshold", VOLATILITY_THRESHOLD)
        M.volatile = set(vol.get("volatile_keys", []))
        M.planned = True
        return codec

    @classmethod
    def from_model_json(cls, model_json: str) -> "ProvPackCodec":
        """Convenience: `from_model(json.loads(model_json))`."""
        return cls.from_model(json.loads(model_json))

    # --- decoding -----------------------------------------------------------

    def _ctx(self) -> Dict[str, Any]:
        if self._decode_ctx is None:
            T = self._M.D.table
            self._decode_ctx = {"T": T, "templates": _decode_templates(self._M.reg.texts, T)}
        return self._decode_ctx

    def decompress(self, view: Any) -> Any:
        """Exact inverse of `compress` (canonical-JSON equal)."""
        return decompress_doc(view, self._ctx())

    def section_kinds(self, view: Any) -> Dict[str, str]:
        """Which transform encoded each section of a view (for inspection and
        tests): {name: "node" | "edge" | "bundle" | "generic"}. Sections of
        bundle members are listed as "bundle/<bundle id>/<name>"."""
        T = self._M.D.table
        Ls = _decode_local(view[0], T)

        def R(r: int) -> str:
            return Ls[r] if r >= 0 else T[-1 - r]

        out: Dict[str, str] = {}

        def walk(b: Dict[str, Any], prefix: str) -> None:
            for kr, val in b.items():
                name = prefix + R(int(kr))
                if isinstance(val, dict) and len(val) == 1 and BUNDLE_MARKER in val:
                    out[name] = "bundle"
                    bids, bodies = val[BUNDLE_MARKER]
                    for bi, bb in zip(bids, bodies):
                        walk(bb, f"{name}/{R(bi)}/")
                elif isinstance(val, list) or (isinstance(val, dict) and len(val) == 1 and
                                               (NODE_MARKER in val or EDGE_MARKER in val)):
                    out[name] = "node" if name.rsplit("/", 1)[-1] in NODE_SECTIONS else "edge"
                else:
                    out[name] = "generic"
        if len(view) == 3:
            walk(view[2], "")
        return out

    # --- statistics -------------------------------------------------------------

    @property
    def n_templates(self) -> int:
        return len(self._M.reg.texts)

    @property
    def n_strings(self) -> int:
        return len(self._M.D.table)

    @property
    def volatile_keys(self) -> List[str]:
        return sorted(self._M.volatile)

    def compress_directory(self, input_dir: str, out_dir: str,
                           verify: bool = False) -> Dict[str, Any]:
        """Compress a corpus directory to `out_dir` (delegates to run_corpus,
        with its own fresh model)."""
        return run_corpus(input_dir, out_dir, verify=verify)


# =============================================================================
# Main compression pipeline
# =============================================================================

def _load(fp: str) -> Any:
    with open(fp, "r", encoding="utf-8") as f:
        return json.load(f)


class _DocFiles:
    """Re-iterable corpus: yields each parsed document. The first iteration
    skips unreadable files and bare top-level strings (with a warning) and
    remembers the rest; later iterations replay exactly those."""

    def __init__(self, paths: List[str], root: str) -> None:
        self.paths = paths
        self.root = root
        self.ok: Optional[List[str]] = None

    def __iter__(self):
        first = self.ok is None
        ok: List[str] = []
        for fp in (self.paths if first else self.ok):
            try:
                doc = _load(fp)
            except Exception as e:
                print(f"[WARN] Skipping {os.path.relpath(fp, self.root)}: {e}")
                continue
            if isinstance(doc, str):
                print(f"[WARN] Skipping {os.path.relpath(fp, self.root)}: bare top-level string")
                continue
            ok.append(fp)
            yield doc
        if first:
            self.ok = ok


def run_corpus(input_dir: str, out_dir: str, verify: bool = False) -> Dict[str, Any]:
    """Compress an entire PROV-JSON corpus losslessly (plan, census, encode).

    1. Read-only passes: string document frequencies + attribute volatility,
       then a template census (templates numbered by how many documents use them).
    2. Encode every document; persist the model and the per-document views.
    3. If verify: reconstruct each document FROM THE PERSISTED ARTIFACT ALONE
       and compare canonically to the original (this check can fail).
    """
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(os.path.join(out_dir, "compressed_graphs"), exist_ok=True)

    file_paths = find_json_files_recursive(input_dir)
    print(f"[INFO] Found {len(file_paths)} JSON files recursively")

    corpus = _DocFiles(file_paths, input_dir)
    t0 = time.time()
    codec = ProvPackCodec()
    codec.fit(corpus)          # read-only passes: plan + template census
    readable = corpus.ok or []
    t_fit = time.time() - t0
    print(f"[INFO] Pass 1 (plan) done in {t_fit:.2f}s: {codec.n_strings:,} shared strings, "
          f"{len(codec.volatile_keys)} volatile keys, {codec.n_templates:,} templates")

    M = codec._M
    rows: List[Dict[str, Any]] = []
    processed: List[str] = []
    total_nodes = total_edges = total_records = 0
    for i, fp in enumerate(readable):
        if (i + 1) % 1000 == 0 or (i + 1) == len(readable):
            print(f"[INFO] Compressing file {i+1}/{len(readable)}...")
        rel = os.path.relpath(fp, input_dir)
        raw = _load(fp)
        view, used, n_nodes, n_records = compress_doc(raw, M)
        n_edges = count_edges(raw)
        total_nodes += n_nodes
        total_edges += n_edges
        total_records += n_records
        outp = os.path.join(out_dir, "compressed_graphs", rel)
        os.makedirs(os.path.dirname(outp), exist_ok=True)
        with open(outp, "w", encoding="utf-8") as f:
            f.write(_dumps(view))
        processed.append(rel)
        rows.append({"graph": rel, "orig_nodes": n_nodes, "orig_edges": n_edges,
                     "records": n_records, "templates_used": len(used)})
    t1 = time.time()
    n_strings, n_templates = codec.n_strings, codec.n_templates
    print(f"[INFO] Compressed {len(processed)} files: {n_strings:,} global strings, "
          f"{n_templates:,} templates in {t1-t0:.2f}s")

    with open(os.path.join(out_dir, "compressed_corpus.json"), "w", encoding="utf-8") as f:
        f.write(codec.dump_model_json())
    with open(os.path.join(out_dir, "benchmarks.csv"), "w", encoding="utf-8") as f:
        cols = ["graph", "orig_nodes", "orig_edges", "records", "templates_used"]
        f.write(",".join(cols) + "\n")
        for r in rows:
            f.write(",".join(str(r[k]) for k in cols) + "\n")
    del codec, M

    failures = None
    if verify:
        print("[INFO] Verifying lossless round-trip from persisted artifact...")
        failures = 0
        ctx = _load_global_tables(out_dir)
        with open(os.path.join(out_dir, "decompressed_sanity.jsonl"), "w", encoding="utf-8") as sf:
            for rel in processed:
                view = _load(os.path.join(out_dir, "compressed_graphs", rel))
                ok = canonical(decompress_doc(view, ctx)) == canonical(_load(os.path.join(input_dir, rel)))
                if not ok:
                    failures += 1
                sf.write(json.dumps({"graph": rel, "canonical_ok": ok}) + "\n")
        del ctx
        if failures == 0:
            print(f"[INFO] Round-trip OK: {len(processed)}/{len(processed)} documents reconstructed exactly.")
        else:
            print(f"[ERROR] LOSSY: {failures}/{len(processed)} documents failed canonical round-trip!")

    agg = {
        "graphs": len(processed),
        "total_supernodes": n_templates,
        "templates": n_templates,
        "dict_strings": n_strings,
        "orig_nodes": total_nodes,
        "orig_edges": total_edges,
        "records": total_records,
        "lossless": (failures == 0) if failures is not None else None,
        "roundtrip_failures": failures,
    }
    print("\n[RESULTS]")
    print(f"  Documents:        {len(processed):,}")
    print(f"  Records:          {total_records:,} ({total_nodes:,} nodes, {total_edges:,} relations)")
    print(f"  Templates:        {n_templates:,}")
    print(f"  Global strings:   {n_strings:,}")
    if failures is not None:
        print(f"  Lossless:         {agg['lossless']} (round-trip failures: {failures})")
    return {"rows": rows, "agg": agg, "out_dir": out_dir}


# =============================================================================
# Standalone verification (original corpus vs compressed corpus)
# =============================================================================

def verify_corpus(orig_dir: str, compressed_dir: str) -> Dict[str, Any]:
    """Reconstruct from `compressed_dir` and compare canonically to `orig_dir`."""
    tmp = tempfile.mkdtemp(prefix="prov_pack_verify_")
    try:
        decompress_corpus(compressed_dir, tmp)
        checked = failures = 0
        mismatches: List[str] = []
        for fp in find_json_files_recursive(orig_dir):
            rel = os.path.relpath(fp, orig_dir)
            recon_path = os.path.join(tmp, rel)
            if not os.path.exists(recon_path):
                failures += 1
                mismatches.append(f"{rel} (no reconstruction produced)")
                continue
            checked += 1
            if canonical(_load(fp)) != canonical(_load(recon_path)):
                failures += 1
                mismatches.append(rel)
        return {"checked": checked, "failures": failures,
                "lossless": failures == 0, "mismatches": mismatches[:20]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# =============================================================================
# Public single-document helpers
# =============================================================================

def compress_document(doc: Any) -> Dict[str, Any]:
    """Compress one document into a self-contained package
    {"prov-pack": <version>, "model": ..., "view": ...} that round-trips on its
    own. For many documents prefer one shared `ProvPackCodec`."""
    codec = ProvPackCodec()
    if not isinstance(doc, str):
        codec.fit([doc])
    view = codec.compress(doc)
    return {"prov-pack": __version__, "model": codec.dump_model(), "view": view}


def decompress_document(package: Dict[str, Any]) -> Any:
    """Inverse of `compress_document`."""
    return ProvPackCodec.from_model(package["model"]).decompress(package["view"])


compress_directory = run_corpus
decompress_directory = decompress_corpus
verify_directory = verify_corpus


# =============================================================================
# CLI
# =============================================================================

def cmd_compress(args):
    res = run_corpus(args.input, args.out, verify=args.verify)
    print(json.dumps(res["agg"], indent=2))
    if args.verify and not res["agg"]["lossless"]:
        raise SystemExit(1)


def cmd_decompress(args):
    n = decompress_corpus(args.input, args.out)
    print(json.dumps({"reconstructed_files": n, "output_dir": args.out}, indent=2))


def cmd_verify(args):
    res = verify_corpus(args.orig, args.compressed)
    print(json.dumps(res, indent=2))
    if not res["lossless"]:
        raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser(description="PROV-PACK: lossless structural compression for PROV-JSON corpora")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compress", help="Compress a corpus (structural stage, two passes)")
    c.add_argument("--input", required=True, help="Directory with PROV-JSON files")
    c.add_argument("--out", required=True, help="Output directory")
    c.add_argument("--verify", action="store_true", help="Run lossless round-trip verification")
    c.set_defaults(func=cmd_compress)
    d = sub.add_parser("decompress", help="Reconstruct originals from a compressed corpus")
    d.add_argument("--input", required=True, help="Compressed corpus directory (run_corpus output)")
    d.add_argument("--out", required=True, help="Directory for reconstructed documents")
    d.set_defaults(func=cmd_decompress)
    v = sub.add_parser("verify", help="Verify a compressed corpus reconstructs the originals")
    v.add_argument("--orig", required=True, help="Original corpus directory")
    v.add_argument("--compressed", required=True, help="Compressed corpus directory")
    v.set_defaults(func=cmd_verify)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
