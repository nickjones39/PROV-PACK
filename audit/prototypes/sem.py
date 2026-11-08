"""Prototype lossless semantic pre/post-pass for PROV-JSON (estimate only, not the codec).

sem_encode(doc) -> doc' ; sem_decode(doc') -> doc, with canonical(sem_decode(sem_encode(d))) == canonical(d).
Transforms (each applied only when the exact original string is reproduced):
  T  ISO-8601 timestamps -> integer offset from the document's earliest time (+ format code)
  I  edge prov:time equal to the referenced activity's start/end time -> implied marker
  J  strings holding JSON (sorted keys) -> parsed structure (so its keys/values get interned)
  H  hex digests (md5/sha1/sha256, optional short prefix/suffix) -> base64url (keys and values)
"""
import base64, calendar, json, re
from datetime import datetime, timedelta

S = "~"   # printable sentinel (json escapes \x7f to 6 bytes); docs with a string starting "~" pass through untouched
KT, KI, KJ, META = S + "t", S + "i", S + "j", S + "sem"
TS = re.compile(r"^(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)?$")
HEX = re.compile(r"^(.{0,24}?)([0-9a-f]{64}|[0-9a-f]{40}|[0-9a-f]{32})(.{0,16})$", re.S)
F = 64
JSTYLES = [dict(sort_keys=True, separators=(",", ":"), ensure_ascii=False),
           dict(sort_keys=True, separators=(",", ":")),
           dict(sort_keys=True, ensure_ascii=False),
           dict(sort_keys=True)]
EPOCH = datetime(1970, 1, 1)


def _strings(o):
    if isinstance(o, str):
        yield o
    elif isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _strings(v)
    elif isinstance(o, list):
        for v in o:
            yield from _strings(v)


def _ts_parts(s):
    m = TS.match(s)
    if not m:
        return None
    Y, M, D, h, mi, se, fr, tz = m.groups()
    try:
        secs = calendar.timegm((int(Y), int(M), int(D), int(h), int(mi), int(se), 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    return secs, (len(fr) if fr else 0), (int(fr) if fr else 0), (tz or "")


def _ts_fmt(secs, n, frac, tz):
    d = EPOCH + timedelta(seconds=secs)
    return d.strftime("%Y-%m-%dT%H:%M:%S").rjust(19, "0") + (("." + str(frac).zfill(n)) if n else "") + tz


class _Enc:
    def __init__(self, base):
        self.base, self.fmts = base, []

    def ts(self, s):
        p = _ts_parts(s)
        if p is None:
            return None
        secs, n, frac, tz = p
        if _ts_fmt(secs, n, frac, tz) != s:
            return None
        key = f"{n}|{tz}"
        if key not in self.fmts:
            if len(self.fmts) >= F:
                return None
            self.fmts.append(key)
        return {KT: (((secs - self.base) * 10 ** n + frac) * F + self.fmts.index(key))}

    def hexs(self, s):
        m = HEX.match(s)
        if not m:
            return s
        pre, hx, suf = m.groups()
        if S in pre or S in suf:
            return s
        return S + "h" + pre + S + base64.urlsafe_b64encode(bytes.fromhex(hx)).decode().rstrip("=") + S + suf

    def val(self, v):
        if isinstance(v, str):
            if v.startswith(S):
                return v
            t = self.ts(v)
            if t is not None:
                return t
            if v[:1] in "{[" and len(v) > 2:
                try:
                    obj = json.loads(v)
                except ValueError:
                    obj = None
                if isinstance(obj, (dict, list)) and not any(x.startswith(S) for x in _strings(obj)):
                    for i, st in enumerate(JSTYLES):
                        if json.dumps(obj, **st) == v:
                            return {KJ: [i, self.val(obj)]}
            return self.hexs(v)
        if isinstance(v, dict):
            return {self.hexs(k): self.val(x) for k, x in v.items()}
        if isinstance(v, list):
            return [self.val(x) for x in v]
        return v


def _implied(doc):
    """Mark edge times implied by the referenced activity's start/end time (recurses into bundles)."""
    if not isinstance(doc, dict):
        return
    acts = doc.get("activity") if isinstance(doc.get("activity"), dict) else {}
    for rel, key, mark in (("used", "prov:startTime", "s"), ("wasGeneratedBy", "prov:endTime", "e")):
        sec = doc.get(rel)
        if not isinstance(sec, dict):
            continue
        for e in sec.values():
            if isinstance(e, dict) and isinstance(e.get("prov:time"), str):
                a = acts.get(e.get("prov:activity"))
                if isinstance(a, dict) and a.get(key) == e["prov:time"]:
                    e["prov:time"] = KI + mark
    b = doc.get("bundle")
    if isinstance(b, dict):
        for nested in b.values():
            _implied(nested)


def sem_encode(doc):
    if not isinstance(doc, dict) or any(x.startswith(S) for x in _strings(doc)):
        return doc
    times = [p[0] for p in (_ts_parts(x) for x in _strings(doc)) if p]
    doc = json.loads(json.dumps(doc))
    _implied(doc)
    E = _Enc(min(times) if times else 0)
    out = E.val(doc)
    out[META] = [E.base, E.fmts]
    return out


class _Dec:
    def __init__(self, base, fmts):
        self.base, self.fmts = base, fmts

    def hexs(self, s):
        if not s.startswith(S + "h"):
            return s
        pre, b, suf = s[2:].split(S, 2)
        return pre + base64.urlsafe_b64decode(b + "=" * (-len(b) % 4)).hex() + suf

    def val(self, v):
        if isinstance(v, str):
            return self.hexs(v)
        if isinstance(v, list):
            return [self.val(x) for x in v]
        if isinstance(v, dict):
            if len(v) == 1:
                if KT in v:
                    q, idx = divmod(v[KT], F)
                    n, tz = self.fmts[idx].split("|", 1)
                    n = int(n)
                    secs, frac = divmod(q, 10 ** n) if n else (q, 0)
                    return _ts_fmt(self.base + secs, n, frac, tz)
                if KJ in v:
                    i, obj = v[KJ]
                    return json.dumps(self.val(obj), **JSTYLES[i])
            return {self.hexs(k): self.val(x) for k, x in v.items()}
        return v


def _unimply(doc):
    if not isinstance(doc, dict):
        return
    acts = doc.get("activity") if isinstance(doc.get("activity"), dict) else {}
    for rel, key in (("used", "prov:startTime"), ("wasGeneratedBy", "prov:endTime")):
        sec = doc.get(rel)
        if isinstance(sec, dict):
            for e in sec.values():
                if isinstance(e, dict) and isinstance(e.get("prov:time"), str) and e["prov:time"].startswith(KI):
                    e["prov:time"] = acts[e["prov:activity"]][key]
    b = doc.get("bundle")
    if isinstance(b, dict):
        for nested in b.values():
            _unimply(nested)


def sem_decode(doc):
    if not isinstance(doc, dict) or META not in doc:
        return doc
    doc = dict(doc)
    base, fmts = doc.pop(META)
    out = _Dec(base, fmts).val(doc)
    _unimply(out)
    return out
