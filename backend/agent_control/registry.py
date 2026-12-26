"""RT-01: no agent runs unregistered. Registry + spawn gate.

Rules (all fail-closed, default-deny):
- Root agents exist only via an issuer-signed registration token.
- A child spawn requires a valid parent token; child scopes must be a
  subset of the parent's, child expiry <= parent expiry, depth bounded.
- Every registration/revocation appends to a hash-chained audit log;
  rewriting history breaks the chain (external anchoring still owed, RT-04).
- Revoked or expired agents authorize nothing, and revoking a parent
  revokes its whole subtree at check time.
"""
from __future__ import annotations
import hashlib, secrets, time
from dataclasses import dataclass, field
from .canonical import canonical_bytes
from .signing import PinnedIssuers, Signer, SignError

MAX_DEPTH = 3
MAX_TTL_SECONDS = 3600  # short-lived scoped tokens only

class RegistryError(ValueError):
    pass

@dataclass
class AgentRecord:
    agent_id: str
    owner: str
    purpose: str
    scopes: frozenset
    parent_agent_id: str | None
    depth: int
    issued_at: int
    expires_at: int
    scaffold_digest: str
    revoked: bool = False
    agent_public_key: str = ""  # b64 raw Ed25519, issuer-bound at register

@dataclass
class AuditLog:
    entries: list = field(default_factory=list)
    def append(self, event: dict) -> str:
        prev = self.entries[-1]["hash"] if self.entries else "0" * 64
        body = {**event, "prev_hash": prev}
        h = hashlib.sha256(canonical_bytes(body)).hexdigest()
        self.entries.append({**body, "hash": h})
        return h
    def verify(self) -> bool:
        prev = "0" * 64
        for e in self.entries:
            body = {k: v for k, v in e.items() if k != "hash"}
            if body.get("prev_hash") != prev:
                return False
            if hashlib.sha256(canonical_bytes(body)).hexdigest() != e["hash"]:
                return False
            prev = e["hash"]
        return True

class Registry:
    def __init__(self, pins: PinnedIssuers, *, clock=time.time,
                 allowed_issuers=None):
        # allowed_issuers: role allowlist for registration tokens. Wiring
        # always passes it explicitly (disjoint from monitor identities);
        # None keeps unit/package construction working but is not a
        # production posture.
        self._pins, self._clock = pins, clock
        self.allowed_issuers = (frozenset(allowed_issuers)
                                if allowed_issuers is not None else None)
        self.agents: dict[str, AgentRecord] = {}
        self.audit = AuditLog()

    # -- issuance (operator / parent side) ---------------------------------
    def registration_payload(self, *, owner, purpose, scopes, scaffold_digest,
                             ttl_seconds, parent_agent_id=None, depth=0,
                             agent_id=None, agent_public_key="") -> dict:
        now = int(self._clock())
        if not (0 < ttl_seconds <= MAX_TTL_SECONDS):
            raise RegistryError("ttl out of bounds")
        if not scopes:
            raise RegistryError("agent must have at least one explicit scope")
        return {"kind": "agent_registration", "agent_id": agent_id or
                "agt_" + secrets.token_hex(12), "owner": owner,
                "purpose": purpose, "scopes": sorted(scopes),
                "parent_agent_id": parent_agent_id, "depth": depth,
                "issued_at": now, "expires_at": now + ttl_seconds,
                "scaffold_digest": scaffold_digest,
                "agent_public_key": agent_public_key,
                "nonce": secrets.token_hex(16)}

    def register(self, token: str) -> AgentRecord:
        p = self._pins.verify(token, allowed_issuers=self.allowed_issuers)
        if p.get("kind") != "agent_registration":
            raise RegistryError("not a registration token")
        now = int(self._clock())
        if p["expires_at"] <= now or p["issued_at"] > now + 60:
            raise RegistryError("registration expired or not yet valid")
        if p["agent_id"] in self.agents:
            raise RegistryError("agent_id already registered (replay)")
        parent_id = p.get("parent_agent_id")
        if parent_id is None:
            if p["depth"] != 0:
                raise RegistryError("root agent must have depth 0")
        else:
            parent = self.agents.get(parent_id)
            if parent is None or not self._live(parent, now):
                raise RegistryError("parent unregistered/revoked/expired")
            if not set(p["scopes"]) <= set(parent.scopes):
                raise RegistryError("child scopes exceed parent (escalation)")
            if p["expires_at"] > parent.expires_at:
                raise RegistryError("child outlives parent")
            if p["depth"] != parent.depth + 1 or p["depth"] > MAX_DEPTH:
                raise RegistryError("spawn depth violation")
        agent_key = p.get("agent_public_key") or ""
        if agent_key:
            import base64
            try:
                raw = base64.b64decode(agent_key, validate=True)
            except Exception as e:
                raise RegistryError(f"agent_public_key malformed: {e}") from e
            if len(raw) != 32:
                raise RegistryError("agent_public_key must be raw 32 bytes")
        rec = AgentRecord(p["agent_id"], p["owner"], p["purpose"],
                          frozenset(p["scopes"]), parent_id, p["depth"],
                          p["issued_at"], p["expires_at"], p["scaffold_digest"],
                          agent_public_key=agent_key)
        self.agents[rec.agent_id] = rec
        self.audit.append({"event": "register", "agent_id": rec.agent_id,
                           "parent_agent_id": parent_id, "at": now})
        return rec

    def revoke(self, agent_id: str, *, reason: str) -> None:
        rec = self.agents.get(agent_id)
        if rec is None:
            raise RegistryError("unknown agent")
        rec.revoked = True
        self.audit.append({"event": "revoke", "agent_id": agent_id,
                           "reason": reason, "at": int(self._clock())})

    # -- persistence: revocations must survive restart -----------------------
    def save(self, path) -> None:
        import json, os
        from pathlib import Path
        data = {"agents": [{**vars(r), "scopes": sorted(r.scopes)}
                           for r in self.agents.values()],
                "audit": self.audit.entries}
        tmp = Path(str(path) + ".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)  # atomic

    @classmethod
    def load(cls, path, pins: PinnedIssuers, *, clock=time.time,
             allowed_issuers=None) -> "Registry":
        import json
        from pathlib import Path
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        reg = cls(pins, clock=clock, allowed_issuers=allowed_issuers)
        for a in data["agents"]:
            a["scopes"] = frozenset(a["scopes"])
            reg.agents[a["agent_id"]] = AgentRecord(**a)
        reg.audit.entries = data["audit"]
        if not reg.audit.verify():
            raise RegistryError("persisted audit chain broken; refusing load")
        return reg

    # -- authorization (hot path) -------------------------------------------
    def _live(self, rec: AgentRecord, now: int) -> bool:
        cur: AgentRecord | None = rec
        seen = set()
        while cur is not None:
            if cur.agent_id in seen or cur.revoked or cur.expires_at <= now:
                return False
            seen.add(cur.agent_id)
            if cur.parent_agent_id is None:
                return cur.depth == 0
            cur = self.agents.get(cur.parent_agent_id)
            if cur is None:
                return False  # ancestor missing: fail closed
        return False

    def authorize(self, agent_id: str, scope: str, *,
                  scaffold_digest: str) -> tuple[bool, str]:
        """Default-deny. Returns (allowed, reason)."""
        rec = self.agents.get(agent_id)
        if rec is None:
            return False, "unregistered agent (RT-01)"
        if not self._live(rec, int(self._clock())):
            return False, "agent or ancestor revoked/expired"
        if scope not in rec.scopes:
            return False, f"scope {scope!r} not granted (default-deny)"
        if scaffold_digest != rec.scaffold_digest:
            return False, "scaffold digest mismatch (RT-03)"
        return True, "ok"
