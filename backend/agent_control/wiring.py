"""Env wiring for RT-01/03/08 (canonical-branch wiring, Dec 25 2026).

Modes (AGENT_CONTROL_MODE):
  off     (default) -> returns None; service behaves exactly as before.
  shadow  -> gate decisions computed + audit-logged, requests proceed.
             Detection only; never a battery pass.
  enforce -> unregistered / scaffold-drift / monitor-disagreement HALT
             before the handler (and, by middleware order, before payment).

shadow/enforce require AGENT_CONTROL_CONFIG=<path to JSON>:
{
  "service": "lucience" | "repoguard",
  "min_pin_version": 1,
  "pins": {"<issuer_id>": {"kind": "ed25519", "public_key": "<b64 raw32>"}},
  "registry_state": "/path/registry.json",
  "scaffold_root": "/path/to/service/root",
  "scaffold_pin_file": "/path/scaffold-pin.txt",   // or "scaffold_pin": "<token>"
  "monitor_a": {"id": "monitor-a", "private_key": "<b64 raw32>"},
  "monitor_b": {"id": "monitor-b", "private_key": "<b64 raw32>"}
}
Fail-closed: malformed config, HMAC pins in enforce (symmetric verifier
can forge), monitor key not matching its pin, shared monitor key,
missing registry state in enforce, or scaffold mismatch in enforce all
raise at startup instead of serving unmonitored.

Honest limit: monitors run in-process with keys from config, so a host
compromise that reads config defeats independence. Separate processes/
hosts + secret broker remain owed (witness decision); enforce here is
prevention against rogue agents, not against the host operator.
"""
from __future__ import annotations
import base64, json, os
from pathlib import Path
from .gate import AgentControlGate
from .monitors import Arbiter, BehaviorMonitor, RuleMonitor
from .registry import Registry
from .scaffold import ScaffoldPin
from .signing import Ed25519Signer, PinnedIssuers


class WiringError(RuntimeError):
    pass


def _b64(s: str) -> bytes:
    return base64.b64decode(s, validate=True)


def build_from_env(*, service: str, scaffold_root: Path,
                   env: dict | None = None):
    """Returns (gate, pins) or None when mode=off."""
    env = os.environ if env is None else env
    mode = (env.get("AGENT_CONTROL_MODE") or "off").strip().lower()
    if mode == "off":
        return None
    if mode not in ("shadow", "enforce"):
        raise WiringError(f"AGENT_CONTROL_MODE={mode!r} not in off|shadow|enforce")
    cfg_path = env.get("AGENT_CONTROL_CONFIG")
    if not cfg_path:
        raise WiringError(f"AGENT_CONTROL_MODE={mode} requires AGENT_CONTROL_CONFIG")
    try:
        cfg = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    except Exception as e:
        raise WiringError(f"agent-control config unreadable: {e}") from e
    if cfg.get("service") != service:
        raise WiringError(f"config service {cfg.get('service')!r} != {service!r}")
    pins_cfg = cfg.get("pins") or {}
    if len(pins_cfg) < 3:
        raise WiringError("pins must include registration issuer + two monitors")
    pins = {}
    for issuer, spec in pins_cfg.items():
        kind = spec.get("kind")
        if mode == "enforce" and kind != "ed25519":
            raise WiringError(f"pin {issuer!r} kind {kind!r}: enforce requires ed25519")
        key_field = "public_key" if kind == "ed25519" else "key"
        try:
            pins[issuer] = (kind, _b64(spec[key_field]))
        except Exception as e:
            raise WiringError(f"pin {issuer!r} malformed: {e}") from e
    pinned = PinnedIssuers(pins)

    monitors = []
    for name in ("monitor_a", "monitor_b"):
        m = cfg.get(name) or {}
        mid, priv_b64 = m.get("id"), m.get("private_key")
        if not mid or not priv_b64:
            raise WiringError(f"{name} requires id + private_key")
        if mid not in pins:
            raise WiringError(f"{name} id {mid!r} has no pinned public key")
        try:
            signer = Ed25519Signer(mid, _b64(priv_b64))
        except Exception as e:
            raise WiringError(f"{name} private key malformed: {e}") from e
        # Private key must correspond to the pin, else verdicts never verify
        # (fail at startup, not as a silent always-HALT / misdiagnosis).
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey)
        from cryptography.hazmat.primitives import serialization
        pub = Ed25519PrivateKey.from_private_bytes(_b64(priv_b64)).public_key(
        ).public_bytes(serialization.Encoding.Raw,
                       serialization.PublicFormat.Raw)
        if pins[mid][1] != pub:
            raise WiringError(f"{name} private key does not match pinned public key")
        monitors.append(signer)
    if monitors[0].issuer_id == monitors[1].issuer_id:
        raise WiringError("monitors must be two distinct identities")
    if cfg["monitor_a"]["private_key"] == cfg["monitor_b"]["private_key"]:
        raise WiringError("monitors share a private key; not independent")
    if not (set(pins) - {monitors[0].issuer_id, monitors[1].issuer_id}):
        raise WiringError("no registration issuer pin distinct from monitors")

    root = Path(cfg.get("scaffold_root") or scaffold_root)
    pin_token = cfg.get("scaffold_pin")
    if not pin_token and cfg.get("scaffold_pin_file"):
        pin_token = Path(cfg["scaffold_pin_file"]).read_text(
            encoding="utf-8").strip()
    if not pin_token:
        raise WiringError("scaffold_pin or scaffold_pin_file required")
    scaffold = ScaffoldPin(pin_token, pinned, service=service,
                           min_pin_version=int(cfg.get("min_pin_version", 1)))
    ok, reason = scaffold.verify_tree(root)
    if not ok and mode == "enforce":
        raise WiringError(f"scaffold integrity halt at startup: {reason}")

    state = cfg.get("registry_state")
    if state and Path(state).is_file():
        registry = Registry.load(state, pinned)
    elif mode == "enforce":
        raise WiringError("registry_state file required in enforce mode")
    else:
        registry = Registry(pinned)

    gate = AgentControlGate(
        registry=registry, scaffold=scaffold, scaffold_root=root,
        rule_monitor=RuleMonitor(registry, monitors[0]),
        behavior_monitor=BehaviorMonitor(monitors[1]),
        arbiter=Arbiter(pinned, (monitors[0].issuer_id,
                                 monitors[1].issuer_id)),
        mode=mode)
    return gate, pinned
