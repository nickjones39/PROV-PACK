"""Prototype edge-attribute templating for the CompProGraph codec (monkeypatch; prototype only).

Edge attributes outside REL_SCHEMA ("extras") are split like node records (split_record) and the
structural part is interned in the shared SupernodeRegistry. Extras cell forms:
    0            no extras                       (unchanged from the codec)
    k (int > 0)  template k-1 only
    [k, r]       template k plus encoded residual r
    {...}        the codec's plain enc form (still decoded)
install() patches compress and decompress in the codec module; call it before compressing.
"""
import compprograph_compress as C

_orig_encode = C._encode_edge_section
_REG = [None]


def _encode_edge_section(rel, section, D):
    out = _orig_encode(rel, section, D)
    if out is None:
        return None
    eids, cols, _ = out[C.EDGE_MARKER]
    schema = set(C.REL_SCHEMA[rel])
    extras = []
    for ev in section.values():
        extra = {k: v for k, v in ev.items() if k not in schema}
        if not extra:
            extras.append(0)
            continue
        t, r = C.split_record(extra)
        tid = _REG[0].intern(t)
        extras.append([tid, C.enc(r, D)] if r else tid + 1)
    return {C.EDGE_MARKER: [eids, cols, extras]}


def decompress_doc(view, ctx):
    T, templates, rel_schema = ctx["T"], ctx["templates"], ctx["rel_schema"]
    if not isinstance(view, dict):
        return C.dec(view, T)
    doc = {}
    for key, val in view.items():
        if isinstance(val, dict) and C.NODE_MARKER in val and len(val) == 1:
            ids, refs, res = val[C.NODE_MARKER]
            section = {}
            for i, nid in enumerate(ids):
                record = dict(templates[refs[i]])
                if res[i] != 0:
                    record.update(C.dec(res[i], T))
                section[T[nid]] = record
            doc[key] = section
        elif isinstance(val, dict) and C.EDGE_MARKER in val and len(val) == 1:
            eids, cols, extras = val[C.EDGE_MARKER]
            schema = rel_schema[key]
            section = {}
            for i, eid in enumerate(eids):
                ev = {}
                for ci, fld in enumerate(schema):
                    cell = cols[ci][i]
                    if cell is None:
                        continue
                    ev[fld] = C.dec(cell[0], T) if isinstance(cell, list) else T[cell]
                ex = extras[i]
                if isinstance(ex, int) and not isinstance(ex, bool) and ex > 0:
                    ev.update(templates[ex - 1])
                elif isinstance(ex, list):
                    ev.update(templates[ex[0]])
                    ev.update(C.dec(ex[1], T))
                elif ex != 0:
                    ev.update(C.dec(ex, T))
                section[T[eid]] = ev
            doc[key] = section
        elif isinstance(val, dict) and C.BUNDLE_MARKER in val and len(val) == 1:
            bids, bviews = val[C.BUNDLE_MARKER]
            doc[key] = {T[b]: decompress_doc(bviews[i], ctx) for i, b in enumerate(bids)}
        else:
            doc[key] = C.dec(val, T)
    return doc


def install(codec):
    """Patch the module for this process and bind the registry of `codec`."""
    _REG[0] = codec._reg
    C._encode_edge_section = _encode_edge_section
    C.decompress_doc = decompress_doc
