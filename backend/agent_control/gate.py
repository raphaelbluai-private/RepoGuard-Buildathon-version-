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
                 mode: str = "enforce"):
        if mode not in ("enforce", "shadow"):
            raise ValueError("mode must be enforce or shadow")
        self.registry, self.scaffold, self.root = registry, scaffold, scaffold_root
        self.a, self.b, self.arbiter, self.mode = (
            rule_monitor, behavior_monitor, arbiter, mode)

    def check(self, req: ActionRequest) -> tuple[bool, str]:
        # RT-03 first: a tampered scaffold means the monitors themselves
        # cannot be trusted, so do not even ask them.
        ok, reason = self.scaffold.verify_tree(self.root)
        if not ok:
            return self._finish(req, False, f"HALT scaffold: {reason}")
        if req.scaffold_digest != self.scaffold.root_digest:
            return self._finish(req, False,
                                "HALT scaffold: request digest != pin")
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
