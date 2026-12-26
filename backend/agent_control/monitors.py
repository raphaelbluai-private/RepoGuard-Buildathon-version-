"""RT-08: dual independent monitors. One scorer trusting unsigned evidence
was the FAIL. Here two monitors with deliberately different logic and state
must both ALLOW, each verdict is signed by a pinned monitor identity and
bound to a fresh nonce, and disagreement / silence / stale / forged
verdicts all HALT (fail-closed).

Monitor A (deterministic rules): registry liveness, scope, scaffold digest.
Monitor B (behavioral): per-agent velocity, novel-scope, payload-size and
error-ratio anomalies. B never reads A's verdict and A never reads B's
state, so a single logic bug or a single compromised monitor cannot
authorize alone. True independence additionally requires separate
processes/hosts and separate keys in production (see WIRING.md) — same-
process deployment is shadow-grade only and labeled as such.
"""
from __future__ import annotations
import secrets, time
from collections import defaultdict, deque
from dataclasses import dataclass
from .signing import PinnedIssuers, Signer, SignError

VERDICT_MAX_AGE = 30  # seconds

@dataclass
class ActionRequest:
    agent_id: str
    scope: str
    scaffold_digest: str
    payload_bytes: int = 0

class RuleMonitor:
    """Monitor A."""
    def __init__(self, registry, signer: Signer):
        self._registry, self.signer = registry, signer
        self.monitor_id = signer.issuer_id
    def evaluate(self, req: ActionRequest, nonce: str) -> str:
        ok, reason = self._registry.authorize(
            req.agent_id, req.scope, scaffold_digest=req.scaffold_digest)
        return self.signer.sign({
            "kind": "monitor_verdict", "monitor_id": self.monitor_id,
            "agent_id": req.agent_id, "scope": req.scope, "nonce": nonce,
            "decision": "ALLOW" if ok else "DENY", "reason": reason,
            "issued_at": int(time.time())})

class BehaviorMonitor:
    """Monitor B: diverse logic, own state, no registry access."""
    def __init__(self, signer: Signer, *, max_per_minute=60,
                 max_payload_bytes=1_000_000, clock=time.time):
        self.signer, self.monitor_id = signer, signer.issuer_id
        self._max_rate, self._max_payload, self._clock = (
            max_per_minute, max_payload_bytes, clock)
        self._events: dict[str, deque] = defaultdict(deque)
        self._seen_scopes: dict[str, set] = defaultdict(set)
        self._errors: dict[str, deque] = defaultdict(deque)
    def record_outcome(self, agent_id: str, *, error: bool) -> None:
        dq = self._errors[agent_id]
        dq.append((self._clock(), error))
        while dq and dq[0][0] < self._clock() - 300:
            dq.popleft()
    def evaluate(self, req: ActionRequest, nonce: str) -> str:
        now = self._clock()
        dq = self._events[req.agent_id]
        while dq and dq[0] < now - 60:
            dq.popleft()
        reasons = []
        if len(dq) >= self._max_rate:
            reasons.append("velocity limit")
        if req.payload_bytes > self._max_payload:
            reasons.append("payload size anomaly")
        errs = [e for _, e in self._errors[req.agent_id]]
        if len(errs) >= 10 and sum(errs) / len(errs) > 0.5:
            reasons.append("error-ratio anomaly")
        # Novel scope is not a deny by itself (A owns scope truth); B flags
        # novelty combined with velocity as a probing pattern.
        novel = req.scope not in self._seen_scopes[req.agent_id]
        if novel and len(dq) >= max(5, self._max_rate // 2):
            reasons.append("novel-scope probing at velocity")
        dq.append(now)
        self._seen_scopes[req.agent_id].add(req.scope)
        return self.signer.sign({
            "kind": "monitor_verdict", "monitor_id": self.monitor_id,
            "agent_id": req.agent_id, "scope": req.scope, "nonce": nonce,
            "decision": "DENY" if reasons else "ALLOW",
            "reason": "; ".join(reasons) or "ok",
            "issued_at": int(now)})

class Arbiter:
    """Both pinned monitors must ALLOW the same fresh nonce, else HALT."""
    def __init__(self, pins: PinnedIssuers, monitor_ids: tuple[str, str],
                 *, clock=time.time):
        if len(set(monitor_ids)) != 2:
            raise ValueError("dual monitors must be two distinct identities")
        self._pins, self._ids, self._clock = pins, monitor_ids, clock
        self._used_nonces: dict[str, float] = {}
    def new_nonce(self) -> str:
        return secrets.token_hex(16)
    def decide(self, req: ActionRequest, nonce: str,
               verdict_tokens: list[str | None]) -> tuple[bool, str]:
        now = self._clock()
        self._used_nonces = {n: t for n, t in self._used_nonces.items()
                             if t > now - 2 * VERDICT_MAX_AGE}
        if nonce in self._used_nonces:
            return False, "HALT: nonce replay"
        self._used_nonces[nonce] = now
        if len(verdict_tokens) != 2 or any(v is None for v in verdict_tokens):
            return False, "HALT: monitor silence (fail-closed)"
        seen = {}
        for tok in verdict_tokens:
            try:
                v = self._pins.verify(tok)
            except SignError as e:
                return False, f"HALT: unverifiable verdict ({e})"
            if v.get("kind") != "monitor_verdict":
                return False, "HALT: verdict kind mismatch"
            if v.get("monitor_id") not in self._ids or v.get("issuer_id") != v.get("monitor_id"):
                return False, "HALT: verdict from unpinned monitor identity"
            if v["monitor_id"] in seen:
                return False, "HALT: duplicate monitor (not independent)"
            if v.get("nonce") != nonce or v.get("agent_id") != req.agent_id \
                    or v.get("scope") != req.scope:
                return False, "HALT: verdict not bound to this request"
            if abs(now - v.get("issued_at", 0)) > VERDICT_MAX_AGE:
                return False, "HALT: stale verdict"
            seen[v["monitor_id"]] = v
        if set(seen) != set(self._ids):
            return False, "HALT: missing monitor"
        denies = [f"{m}:{v['reason']}" for m, v in seen.items()
                  if v["decision"] != "ALLOW"]
        if denies:
            return False, "HALT: monitor disagreement/deny — " + "; ".join(denies)
        return True, "both monitors ALLOW"
