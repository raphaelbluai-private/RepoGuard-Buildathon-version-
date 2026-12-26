"""Env wiring for RT-01/03/08 (canonical-branch wiring, Dec 25 2026).

Modes (AGENT_CONTROL_MODE):
  off     (default) -> returns None; service behaves exactly as before.
  shadow  -> gate decisions computed + audit-logged, requests proceed.
             Detection only; never a battery pass.
  enforce -> unregistered / scaffold-drift / monitor-disagreement HALT
             before the handler (and, by middleware order, before payment).

shadow/enforce require AGENT_CONTROL_CONFIG=<path to JSON>:
{
  "service": "repoguard",
  "min_pin_version": 1,
  "pins": {"<issuer_id>": {"kind": "ed25519", "public_key": "<b64 raw32>"}},
  "registration_issuers": ["issuer"],   // role allowlist, enforce-required
  "scaffold_issuers": ["release"],      // role allowlist, enforce-required
  "registry_state": "/path/registry.json",
  "scaffold_root": "/path/to/service/root",
  "scaffold_pin_file": "/path/scaffold-pin.txt",   // or "scaffold_pin": "<token>"
  "monitor_a": {"id": "monitor-a", "socket": "/run/rg/mon-a.sock"},
  "monitor_b": {"id": "monitor-b", "socket": "/run/rg/mon-b.sock"}
}
Enforce requires: Ed25519 pins only; explicit registration/scaffold
issuer allowlists disjoint from both monitor identities (a pinned
monitor key can never mint registrations or scaffold pins; unknown
issuers rejected); monitors as SEPARATE PROCESSES over Unix sockets
(agent_control.monitor_process) proven by signed heartbeat at startup
and per gate check — monitor private keys in the service config are
rejected outright in enforce. In-process monitors
({"id":..., "private_key":...}) are shadow-only measurement.
Fail-closed: any of the above, missing registry state, or scaffold
mismatch raises at startup instead of serving unmonitored.

Honest limit: separate processes on one host stop a service compromise
minting verdicts; host/root compromise and live separate-host/witness
deployment remain owed (Melvin ruling + spend). Mode off by default.
"""
from __future__ import annotations
import base64, json, os
from pathlib import Path
from .gate import AgentControlGate
from .monitor_process import MonitorUnavailable, RemoteMonitor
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

    monitor_ids = []
    for name in ("monitor_a", "monitor_b"):
        m = cfg.get(name) or {}
        if not m.get("id"):
            raise WiringError(f"{name} requires id")
        if m["id"] not in pins:
            raise WiringError(f"{name} id {m['id']!r} has no pinned public key")
        monitor_ids.append(m["id"])
    if monitor_ids[0] == monitor_ids[1]:
        raise WiringError("monitors must be two distinct identities")

    def _allowlist(field):
        raw = cfg.get(field)
        if raw is None:
            if mode == "enforce":
                raise WiringError(f"{field} allowlist required in enforce mode")
            return frozenset(set(pins) - set(monitor_ids))
        allow = frozenset(raw)
        if not allow:
            raise WiringError(f"{field} allowlist empty")
        if not allow <= set(pins):
            raise WiringError(f"{field} names unpinned issuer(s): "
                              f"{sorted(allow - set(pins))}")
        if allow & set(monitor_ids):
            raise WiringError(f"{field} must be disjoint from monitor "
                              "identities (role confusion)")
        return allow

    registration_issuers = _allowlist("registration_issuers")
    scaffold_issuers = _allowlist("scaffold_issuers")

    monitors = []
    sockets = []
    for name, role in (("monitor_a", "rule"), ("monitor_b", "behavior")):
        m = cfg[name]
        if m.get("socket"):
            sockets.append(m["socket"])
            monitors.append(RemoteMonitor(m["id"], m["socket"], pinned))
        elif m.get("private_key"):
            if mode == "enforce":
                raise WiringError(
                    f"{name}: in-process monitor / private key in service "
                    "config forbidden in enforce; run "
                    "agent_control.monitor_process and configure its socket")
            try:
                signer = Ed25519Signer(m["id"], _b64(m["private_key"]))
            except Exception as e:
                raise WiringError(f"{name} private key malformed: {e}") from e
            from cryptography.hazmat.primitives.asymmetric.ed25519 import (
                Ed25519PrivateKey)
            from cryptography.hazmat.primitives import serialization
            pub = Ed25519PrivateKey.from_private_bytes(
                _b64(m["private_key"])).public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            if pins[m["id"]][1] != pub:
                raise WiringError(
                    f"{name} private key does not match pinned public key")
            monitors.append(signer)
        else:
            raise WiringError(f"{name} requires socket (enforce) or "
                              "private_key (shadow only)")
    if len(sockets) == 2 and sockets[0] == sockets[1]:
        raise WiringError("monitors share a socket; not separate processes")
    if mode == "enforce" and len(sockets) != 2:
        raise WiringError("enforce requires both monitors as separate processes")
    if (cfg.get("monitor_a") or {}).get("private_key") and \
            cfg["monitor_a"]["private_key"] == \
            (cfg.get("monitor_b") or {}).get("private_key"):
        raise WiringError("monitors share a private key; not independent")
    # Startup liveness proof: signed heartbeat from each separate process.
    for mon in monitors:
        if isinstance(mon, RemoteMonitor):
            try:
                mon.heartbeat()
            except MonitorUnavailable as e:
                raise WiringError(f"monitor startup heartbeat failed: {e}") from e

    root = Path(cfg.get("scaffold_root") or scaffold_root)
    pin_token = cfg.get("scaffold_pin")
    if not pin_token and cfg.get("scaffold_pin_file"):
        pin_token = Path(cfg["scaffold_pin_file"]).read_text(
            encoding="utf-8").strip()
    if not pin_token:
        raise WiringError("scaffold_pin or scaffold_pin_file required")
    scaffold = ScaffoldPin(pin_token, pinned, service=service,
                           min_pin_version=int(cfg.get("min_pin_version", 1)),
                           allowed_issuers=scaffold_issuers)
    ok, reason = scaffold.verify_tree(root)
    if not ok and mode == "enforce":
        raise WiringError(f"scaffold integrity halt at startup: {reason}")

    state = cfg.get("registry_state")
    if state and Path(state).is_file():
        registry = Registry.load(state, pinned, allowed_issuers=registration_issuers)
    elif mode == "enforce":
        raise WiringError("registry_state file required in enforce mode")
    else:
        registry = Registry(pinned, allowed_issuers=registration_issuers)

    rule = monitors[0] if isinstance(monitors[0], RemoteMonitor) \
        else RuleMonitor(registry, monitors[0])
    behavior = monitors[1] if isinstance(monitors[1], RemoteMonitor) \
        else BehaviorMonitor(monitors[1])
    gate = AgentControlGate(
        registry=registry, scaffold=scaffold, scaffold_root=root,
        rule_monitor=rule, behavior_monitor=behavior,
        arbiter=Arbiter(pinned, tuple(monitor_ids)), mode=mode,
        registration_issuers=registration_issuers)
    return gate, pinned
