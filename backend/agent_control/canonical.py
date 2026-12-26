"""Strict canonical JSON for signing. Stdlib only.

Rejects the divergence classes named in the Dec 23 battery (RT-06 partial):
floats (repr divergence across runtimes), non-NFC strings, duplicate keys,
non-string keys, NaN/Infinity. Anything we sign must round-trip byte-exact.
"""
from __future__ import annotations
import json, unicodedata
from typing import Any

class CanonicalError(ValueError):
    pass

def _check(v: Any) -> Any:
    if v is None or isinstance(v, bool) or isinstance(v, int):
        return v
    if isinstance(v, float):
        raise CanonicalError("floats forbidden in signed payloads; use int/str")
    if isinstance(v, str):
        if unicodedata.normalize("NFC", v) != v:
            raise CanonicalError("non-NFC string in signed payload")
        return v
    if isinstance(v, (list, tuple)):
        return [_check(x) for x in v]
    if isinstance(v, dict):
        out = {}
        for k, val in v.items():
            if not isinstance(k, str):
                raise CanonicalError("non-string key in signed payload")
            _check(k)
            out[k] = _check(val)
        return out
    raise CanonicalError(f"unsupported type in signed payload: {type(v).__name__}")

def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(_check(payload), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")

def parse_strict(raw: bytes) -> Any:
    def no_dupes(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise CanonicalError(f"duplicate key: {k}")
            obj[k] = v
        return obj
    def no_floats(s):
        raise CanonicalError("float literal forbidden in signed payload")
    parsed = json.loads(raw.decode("utf-8"), object_pairs_hook=no_dupes,
                        parse_float=no_floats,
                        parse_constant=lambda s: (_ for _ in ()).throw(
                            CanonicalError(f"constant forbidden: {s}")))
    _check(parsed)
    return parsed
