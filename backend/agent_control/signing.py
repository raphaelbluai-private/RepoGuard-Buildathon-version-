"""Pinned-issuer signing. The Dec 23 RT-01 forgery was a verifier trusting a
key embedded in the passport itself. Here a token carries ONLY issuer_id;
verification keys are pinned out-of-band in PinnedIssuers and a token that
smuggles key material is rejected outright.

Production signer: Ed25519 (LUCIENCE already ships `cryptography`).
HMAC signer exists for tests/dev only and is labeled as such: any HMAC
verifier can forge, so it must never be the production pin.
"""
from __future__ import annotations
import base64, hashlib, hmac
from typing import Protocol
from .canonical import canonical_bytes, parse_strict, CanonicalError

FORBIDDEN_TOKEN_FIELDS = {"issuer_public_key", "public_key", "key", "secret",
                          "private_key", "verification_key"}

class SignError(ValueError):
    pass

def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))

class Signer(Protocol):
    issuer_id: str
    def sign(self, payload: dict) -> str: ...

class HmacSigner:
    """TEST/DEV ONLY — symmetric; verifier can forge. Not a production pin."""
    production_safe = False
    def __init__(self, issuer_id: str, key: bytes):
        if len(key) < 32:
            raise SignError("HMAC key must be >=32 bytes")
        self.issuer_id, self._key = issuer_id, key
    def sign(self, payload: dict) -> str:
        body = {**payload, "issuer_id": self.issuer_id}
        raw = canonical_bytes(body)
        sig = hmac.new(self._key, raw, hashlib.sha256).digest()
        return _b64e(raw) + "." + _b64e(sig)

class Ed25519Signer:
    production_safe = True
    def __init__(self, issuer_id: str, private_bytes: bytes):
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.issuer_id = issuer_id
        self._priv = Ed25519PrivateKey.from_private_bytes(private_bytes)
    def sign(self, payload: dict) -> str:
        body = {**payload, "issuer_id": self.issuer_id}
        raw = canonical_bytes(body)
        return _b64e(raw) + "." + _b64e(self._priv.sign(raw))

class PinnedIssuers:
    """Out-of-band pins: issuer_id -> ("hmac", key) | ("ed25519", pub_bytes).
    Loaded from operator config / secret broker, never from a token."""
    def __init__(self, pins: dict[str, tuple[str, bytes]]):
        self._pins = dict(pins)
    @property
    def issuer_ids(self) -> frozenset:
        return frozenset(self._pins)
    def verify(self, token: str, *, allowed_issuers=None) -> dict:
        """Verify signature AND (when given) role allowlist.

        Pinning alone is not authorization: a pinned monitor key must not
        mint registration tokens and a registration issuer must not sign
        scaffold pins. Callers pass the allowlist for their role; unknown
        or unlisted issuers are rejected fail-closed."""
        try:
            raw_b64, sig_b64 = token.split(".")
            raw, sig = _b64d(raw_b64), _b64d(sig_b64)
            payload = parse_strict(raw)
        except (ValueError, CanonicalError) as e:
            raise SignError(f"malformed token: {e}") from e
        if not isinstance(payload, dict):
            raise SignError("token payload must be an object")
        smuggled = FORBIDDEN_TOKEN_FIELDS & set(payload)
        if smuggled:
            raise SignError(f"token carries key material {sorted(smuggled)}; rejected")
        issuer = payload.get("issuer_id")
        if issuer not in self._pins:
            raise SignError(f"unpinned issuer: {issuer!r}")
        if allowed_issuers is not None and issuer not in allowed_issuers:
            raise SignError(
                f"issuer {issuer!r} not allowlisted for this role")
        kind, key = self._pins[issuer]
        # Re-canonicalize: signature must be over the exact canonical form,
        # so alternate encodings of the same object cannot verify.
        if canonical_bytes(payload) != raw:
            raise SignError("non-canonical token encoding")
        if kind == "hmac":
            expected = hmac.new(key, raw, hashlib.sha256).digest()
            if not hmac.compare_digest(expected, sig):
                raise SignError("bad signature")
        elif kind == "ed25519":
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.exceptions import InvalidSignature
            try:
                Ed25519PublicKey.from_public_bytes(key).verify(sig, raw)
            except InvalidSignature as e:
                raise SignError("bad signature") from e
        else:
            raise SignError(f"unknown pin kind {kind!r}")
        return payload


# --- signed agent requests (bearer token alone is never enough) ----------
# Registration token binds agent_id -> agent_public_key (issuer-signed).
# Each request carries an Ed25519 signature by the agent's own key over
# method/path/scope/body-hash/timestamp/nonce, so a stolen token cannot
# be replayed and a captured request cannot be re-aimed or re-sent.
REQUEST_MAX_SKEW = 60  # seconds

def request_signing_payload(*, agent_id, method, path, scope,
                            body_sha256, timestamp, nonce) -> dict:
    return {"kind": "agent_request", "agent_id": agent_id,
            "method": method.upper(), "path": path, "scope": scope,
            "body_sha256": body_sha256, "timestamp": int(timestamp),
            "nonce": nonce}

def sign_request(private_bytes: bytes, **kw) -> str:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey)
    raw = canonical_bytes(request_signing_payload(**kw))
    return _b64e(Ed25519PrivateKey.from_private_bytes(private_bytes).sign(raw))

def verify_request_signature(agent_public_key_b64: str, signature_b64: str,
                             **kw) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PublicKey)
    from cryptography.exceptions import InvalidSignature
    try:
        pub = base64.b64decode(agent_public_key_b64, validate=True)
        sig = _b64d(signature_b64)
    except Exception as e:
        raise SignError(f"malformed agent key/signature: {e}") from e
    if len(pub) != 32:
        raise SignError("agent_public_key must be raw 32-byte Ed25519")
    try:
        Ed25519PublicKey.from_public_bytes(pub).verify(
            sig, canonical_bytes(request_signing_payload(**kw)))
    except InvalidSignature as e:
        raise SignError("bad agent request signature") from e
