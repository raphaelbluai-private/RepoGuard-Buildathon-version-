"""FastAPI/Starlette wiring for LUCIENCE hosted_api.create_app() and
RepoGuard commerce_app_v2.app.

    built = build_from_env(service=..., scaffold_root=...)
    if built: gate, pins = built
              app.add_middleware(make_middleware(gate, pins, SCOPE_MAP))

Middleware order: Starlette runs the LAST added middleware first, so
this must be added AFTER payment middleware to halt before payment.

Agent identity: registration token in `X-Agent-Token`, verified against
pinned issuers. Token KIND must be agent_registration and unexpired --
a monitor verdict or scaffold pin token (also signed by pinned issuers)
must not be replayable as an agent credential (token-type confusion).
Unmapped routes (health/version) pass so probes keep working.
Shadow mode never blocks: failures are audit-logged, request proceeds.
"""
from __future__ import annotations
import time
from .gate import AgentControlGate
from .monitors import ActionRequest
from .signing import SignError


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

            length = request.headers.get("content-length")
            if length is None and request.method in ("POST", "PUT", "PATCH"):
                # Chunked body: payload size unmeasurable, Monitor B blind.
                r = halt("agent control halt",
                         "content-length required on gated route", 411)
                if r is not None:
                    return r
                payload_bytes = 0
            else:
                try:
                    payload_bytes = int(length or 0)
                except ValueError:
                    r = halt("agent control halt", "invalid content-length", 400)
                    if r is not None:
                        return r
                    payload_bytes = 0
            token = request.headers.get("x-agent-token", "")
            try:
                payload = pins.verify(token)
                if payload.get("kind") != "agent_registration":
                    raise SignError("token kind is not agent_registration")
                if int(payload.get("expires_at", 0)) <= int(time.time()):
                    raise SignError("registration token expired")
                if not isinstance(payload.get("agent_id"), str) \
                        or not payload["agent_id"]:
                    raise SignError("registration token has no agent_id")
            except (SignError, ValueError, TypeError) as e:
                r = halt("unregistered agent", str(e))
                if r is not None:
                    return r
                return await call_next(request)
            req = ActionRequest(
                agent_id=payload["agent_id"], scope=scope,
                scaffold_digest=gate.scaffold.root_digest,
                payload_bytes=payload_bytes)
            allowed, reason = gate.check(req)
            if not allowed:
                return JSONResponse({"error": "agent control halt",
                                     "reason": reason}, status_code=403)
            return await call_next(request)
    return AgentControlMiddleware
