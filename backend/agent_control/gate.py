"""Wiring facade: one call in the request path combines RT-01/03/08.

mode="enforce": HALT blocks the action (prevention).
mode="shadow":  decision computed + audit-logged, action proceeds.
Shadow is for staged rollout measurement ONLY; it is detection, not
prevention, and must never be reported as a battery pass.
Every decision appends to the hash-chained audit log.
"""
from __future__ import annotations
from pathlib import Path
from .monitors import ActionRequest, Arbiter, BehaviorMonitor, RuleMonitor
from .registry import Registry
from .scaffold import ScaffoldPin

class AgentControlGate:
    def __init__(self, *, registry: Registry, scaffold: ScaffoldPin,
                 scaffold_root: Path, rule_monitor: RuleMonitor,
                 behavior_monitor: BehaviorMonitor, arbiter: Arbiter,
                 mode: str = "enforce", registration_issuers=None):
        if mode not in ("enforce", "shadow"):
            raise ValueError("mode must be enforce or shadow")
        self.registry, self.scaffold, self.root = registry, scaffold, scaffold_root
        self.a, self.b, self.arbiter, self.mode = (
            rule_monitor, behavior_monitor, arbiter, mode)
        # Role allowlist the adapter verifies registration tokens against.
        self.registration_issuers = (
            frozenset(registration_issuers)
            if registration_issuers is not None else None)

    def check(self, req: ActionRequest) -> tuple[bool, str]:
        # RT-03 first: a tampered scaffold means the monitors themselves
        # cannot be trusted, so do not even ask them.
        ok, reason = self.scaffold.verify_tree(self.root)
        if not ok:
            return self._finish(req, False, f"HALT scaffold: {reason}")
        if req.scaffold_digest != self.scaffold.root_digest:
            return self._finish(req, False,
                                "HALT scaffold: request digest != pin")
        # Separate-process monitors must prove liveness with a fresh
        # signed heartbeat before any verdict is trusted; silence,
        # forgery, or replayed heartbeat = HALT (fail-closed).
        for mon in (self.a, self.b):
            heartbeat = getattr(mon, "heartbeat", None)
            if heartbeat is not None:
                try:
                    heartbeat()
                except Exception as e:
                    return self._finish(
                        req, False,
                        f"HALT monitor heartbeat ({mon.monitor_id}): {e}")
        nonce = self.arbiter.new_nonce()
        verdicts = []
        for mon in (self.a, self.b):
            try:
                verdicts.append(mon.evaluate(req, nonce))
            except Exception as e:  # monitor crash = silence = HALT
                verdicts.append(None)
        allowed, reason = self.arbiter.decide(req, nonce, verdicts)
        return self._finish(req, allowed, reason)

    def _finish(self, req, allowed, reason):
        self.registry.audit.append({
            "event": "gate_decision", "agent_id": req.agent_id,
            "scope": req.scope, "allowed": allowed, "reason": reason,
            "mode": self.mode})
        if self.mode == "shadow":
            return True, f"SHADOW (would {'ALLOW' if allowed else 'HALT'}): {reason}"
        return allowed, reason
