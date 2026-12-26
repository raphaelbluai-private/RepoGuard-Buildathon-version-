"""FastAPI/Starlette wiring for RepoGuard commerce_app_v2.app.

Middleware order: Starlette runs the LAST added middleware first, so
this must be added AFTER payment middleware to halt before payment.

Agent identity (enforce): a registration token alone is a bearer
credential and is NOT sufficient. The token (signed by an allowlisted
registration issuer, short-lived, scope-bearing) binds agent_id to the
agent's Ed25519 public key; every request must additionally carry
  X-Agent-Timestamp, X-Agent-Nonce, X-Agent-Signature
an Ed25519 signature by the agent key over method/path/scope/body-hash/
timestamp/nonce. Stolen token -> no key -> halt. Captured request ->
nonce replay / stale timestamp / re-aimed path or body -> halt.
Monitor verdicts and scaffold pins replayed as agent tokens halt on
kind + issuer allowlist. Unmapped routes (health/products) pass.
Shadow mode never blocks: failures are audit-logged, request proceeds.
"""
from __future__ import annotations
import hashlib, time
from .gate import AgentControlGate
from .monitors import ActionRequest
from .registry import MAX_TTL_SECONDS
from .signing import REQUEST_MAX_SKEW, SignError, verify_request_signature

MAX_GATED_BODY = 2_000_000
NONCE_CACHE_MAX = 10_000


def _scope_for(scope_map: dict[str, str], path: str):
    if path in scope_map:
        return scope_map[path]
    for pattern, scope in scope_map.items():
        if pattern.endswith("/*") and path.startswith(pattern[:-1]):
            return scope
    return None


def make_middleware(gate: AgentControlGate, pins, scope_map: dict[str, str]):
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import JSONResponse

    seen_nonces: dict[str, float] = {}

    class AgentControlMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            scope = _scope_for(scope_map, request.url.path)
            if scope is None or request.method == "OPTIONS":
                return await call_next(request)
            enforce = gate.mode == "enforce"

            def halt(error, reason, status=403):
                if not enforce:  # shadow: record would-HALT, proceed
                    gate.registry.audit.append({
                        "event": "gate_decision", "agent_id": "",
                        "scope": scope, "allowed": False,
                        "reason": f"SHADOW would HALT: {error}: {reason}",
                        "mode": "shadow"})
                    return None
                return JSONResponse({"error": error, "reason": reason},
                                    status_code=status)

            body = await request.body()
            if len(body) > MAX_GATED_BODY:
                r = halt("agent control halt", "gated body too large", 413)
                if r is not None:
                    return r
            token = request.headers.get("x-agent-token", "")
            try:
                payload = pins.verify(
                    token, allowed_issuers=gate.registration_issuers)
                if payload.get("kind") != "agent_registration":
                    raise SignError("token kind is not agent_registration")
                now = int(time.time())
                issued, expires = (int(payload.get("issued_at", 0)),
                                   int(payload.get("expires_at", 0)))
                if expires <= now or issued > now + REQUEST_MAX_SKEW:
                    raise SignError("registration token expired/not yet valid")
                if expires - issued > MAX_TTL_SECONDS:
                    raise SignError("registration token TTL exceeds short-lived cap")
                if not isinstance(payload.get("agent_id"), str) \
                        or not payload["agent_id"]:
                    raise SignError("registration token has no agent_id")
                if scope not in (payload.get("scopes") or []):
                    raise SignError(f"token not scoped for {scope!r}")
                agent_key = payload.get("agent_public_key") or ""
                if not agent_key:
                    raise SignError(
                        "bearer-only token rejected: no bound agent key")
                # Signed request: token possession is not identity.
                ts_raw = request.headers.get("x-agent-timestamp", "")
                nonce = request.headers.get("x-agent-nonce", "")
                signature = request.headers.get("x-agent-signature", "")
                if not ts_raw or not nonce or not signature:
                    raise SignError("unsigned request: signature headers required")
                timestamp = int(ts_raw)
                if abs(now - timestamp) > REQUEST_MAX_SKEW:
                    raise SignError("request timestamp stale/future (replay window)")
                if len(nonce) < 16 or len(nonce) > 128:
                    raise SignError("request nonce malformed")
                verify_request_signature(
                    agent_key, signature, agent_id=payload["agent_id"],
                    method=request.method, path=request.url.path,
                    scope=scope, body_sha256=hashlib.sha256(body).hexdigest(),
                    timestamp=timestamp, nonce=nonce)
                # Replay cache checked only after signature verifies, so
                # an attacker cannot burn a victim's nonce unsigned.
                cutoff = now - 2 * REQUEST_MAX_SKEW
                for old in [n for n, t in seen_nonces.items() if t < cutoff]:
                    del seen_nonces[old]
                if nonce in seen_nonces:
                    raise SignError("request nonce replay")
                if len(seen_nonces) >= NONCE_CACHE_MAX:
                    raise SignError("nonce cache saturated; fail-closed")
                seen_nonces[nonce] = now
            except (SignError, ValueError, TypeError) as e:
                r = halt("unregistered agent", str(e))
                if r is not None:
                    return r
                return await call_next(request)
            req = ActionRequest(
                agent_id=payload["agent_id"], scope=scope,
                scaffold_digest=gate.scaffold.root_digest,
                payload_bytes=len(body))
            allowed, reason = gate.check(req)
            if not allowed:
                return JSONResponse({"error": "agent control halt",
                                     "reason": reason}, status_code=403)
            return await call_next(request)
    return AgentControlMiddleware
