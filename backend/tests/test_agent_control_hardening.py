"""PR #6 RED TEAM PARTIAL fixes: issuer allowlist, signed requests,
monitor process separation. Attack-shaped regression tests."""
import base64, hashlib, json, os, socket, subprocess, sys, threading, time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from agent_control.monitor_process import (MonitorUnavailable, RemoteMonitor,
                                           build_monitor)
from agent_control.monitors import ActionRequest, Arbiter
from agent_control.registry import Registry, RegistryError
from agent_control.scaffold import ScaffoldPin, build_manifest, sign_pin
from agent_control.signing import (Ed25519Signer, PinnedIssuers, SignError,
                                   sign_request, verify_request_signature)
from agent_control.wiring import WiringError, build_from_env

SERVICE, SCOPE = "repoguard", "repoguard:scan"


def _key():
    priv = Ed25519PrivateKey.generate()
    return (priv.private_bytes(serialization.Encoding.Raw,
            serialization.PrivateFormat.Raw, serialization.NoEncryption()),
            priv.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw))


def _world():
    keys = {n: _key() for n in
            ("issuer", "release", "monitor-a", "monitor-b", "agent", "evil")}
    pins = PinnedIssuers({n: ("ed25519", pub) for n, (_, pub) in keys.items()
                          if n not in ("agent", "evil")})
    return keys, pins


def _payload(registry, keys, **over):
    p = registry.registration_payload(
        owner="Ops", purpose="hardening", scopes=[SCOPE],
        scaffold_digest="d" * 64, ttl_seconds=600,
        agent_public_key=base64.b64encode(keys["agent"][1]).decode())
    p.update(over)
    return p


# --- (4) issuer allowlist -------------------------------------------------
def test_unknown_issuer_rejected():
    keys, pins = _world()
    reg = Registry(pins, allowed_issuers={"issuer"})
    tok = Ed25519Signer("evil", keys["evil"][0]).sign(_payload(reg, keys))
    with pytest.raises(SignError, match="unpinned issuer"):
        reg.register(tok)


def test_monitor_key_cannot_mint_registration():
    """Pinned != authorized: monitor-a is pinned but not allowlisted."""
    keys, pins = _world()
    reg = Registry(pins, allowed_issuers={"issuer"})
    tok = Ed25519Signer("monitor-a", keys["monitor-a"][0]).sign(
        _payload(reg, keys))
    with pytest.raises(SignError, match="not allowlisted"):
        reg.register(tok)


def test_registration_issuer_cannot_sign_scaffold_pin(tmp_path):
    keys, pins = _world()
    (tmp_path / "a.py").write_text("x=1\n")
    manifest = build_manifest(tmp_path, ["a.py"])
    pin = sign_pin(manifest, Ed25519Signer("issuer", keys["issuer"][0]),
                   service=SERVICE, required_paths=["a.py"])
    with pytest.raises(SignError, match="not allowlisted"):
        ScaffoldPin(pin, pins, service=SERVICE, allowed_issuers={"release"})
    ok = sign_pin(manifest, Ed25519Signer("release", keys["release"][0]),
                  service=SERVICE, required_paths=["a.py"])
    assert ScaffoldPin(ok, pins, service=SERVICE,
                       allowed_issuers={"release"}).root_digest


def test_allowlisted_issuer_registers():
    keys, pins = _world()
    reg = Registry(pins, allowed_issuers={"issuer"})
    rec = reg.register(Ed25519Signer("issuer", keys["issuer"][0]).sign(
        _payload(reg, keys)))
    assert rec.agent_public_key


# --- (3) signed requests --------------------------------------------------
def _sig(keys, **over):
    kw = dict(agent_id="agt_1", method="POST", path="/v1/repoguard/scan",
              scope=SCOPE, body_sha256=hashlib.sha256(b"{}").hexdigest(),
              timestamp=int(time.time()), nonce="n" * 32)
    kw.update(over)
    return kw, sign_request(keys["agent"][0], **kw)


def test_signed_request_verifies_and_tamper_fails():
    keys, _ = _world()
    kw, sig = _sig(keys)
    pub = base64.b64encode(keys["agent"][1]).decode()
    verify_request_signature(pub, sig, **kw)
    for tamper in ({"path": "/api/scan"}, {"method": "GET"},
                   {"scope": "repoguard:demo"},
                   {"body_sha256": hashlib.sha256(b'{"x":1}').hexdigest()},
                   {"nonce": "m" * 32}, {"agent_id": "agt_2"}):
        with pytest.raises(SignError):
            verify_request_signature(pub, sig, **{**kw, **tamper})


def test_wrong_agent_key_fails():
    keys, _ = _world()
    kw, _ = _sig(keys)
    forged = sign_request(keys["evil"][0], **kw)
    with pytest.raises(SignError, match="bad agent request signature"):
        verify_request_signature(
            base64.b64encode(keys["agent"][1]).decode(), forged, **kw)


# --- (2) monitor process separation ---------------------------------------
def _spawn_monitor(tmp_path, role, name, keys, pin_cfg, state, **extra):
    cfg = {"monitor_id": name,
           "private_key": base64.b64encode(keys[name][0]).decode(),
           "pins": pin_cfg, "registry_state": str(state), **extra}
    path = tmp_path / f"{name}.json"; path.write_text(json.dumps(cfg))
    sock = str(tmp_path / f"{name}.sock")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_control.monitor_process", "--role", role,
         "--config", str(path), "--socket", sock], cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "backend")},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if os.path.exists(sock):
            break
        time.sleep(0.05)
    return proc, sock


def _pin_cfg(keys):
    return {n: {"kind": "ed25519",
                "public_key": base64.b64encode(pub).decode()}
            for n, (_, pub) in keys.items() if n not in ("agent", "evil")}


def _registry_state(tmp_path, keys, pins):
    reg = Registry(pins, allowed_issuers={"issuer"})
    payload = reg.registration_payload(
        owner="Ops", purpose="hardening", scopes=[SCOPE],
        scaffold_digest="d" * 64, ttl_seconds=600,
        agent_public_key=base64.b64encode(keys["agent"][1]).decode())
    rec = reg.register(Ed25519Signer("issuer", keys["issuer"][0]).sign(payload))
    state = tmp_path / "registry.json"; reg.save(state)
    return state, rec.agent_id


def test_remote_monitors_heartbeat_verdict_and_silence(tmp_path):
    keys, pins = _world()
    state, agent_id = _registry_state(tmp_path, keys, pins)
    pa, sa = _spawn_monitor(tmp_path, "rule", "monitor-a", keys,
                            _pin_cfg(keys), state)
    pb, sb = _spawn_monitor(tmp_path, "behavior", "monitor-b", keys,
                            _pin_cfg(keys), state)
    try:
        ma = RemoteMonitor("monitor-a", sa, pins)
        mb = RemoteMonitor("monitor-b", sb, pins)
        assert ma.heartbeat()["seq"] >= 1
        req = ActionRequest(agent_id, SCOPE, "d" * 64, 2)
        arb = Arbiter(pins, ("monitor-a", "monitor-b"))
        nonce = arb.new_nonce()
        ok, reason = arb.decide(req, nonce,
                                [ma.evaluate(req, nonce),
                                 mb.evaluate(req, nonce)])
        assert ok, reason
        # Silence: kill B -> heartbeat + evaluate fail closed.
        pb.kill(); pb.wait()
        with pytest.raises(MonitorUnavailable):
            mb.heartbeat()
        with pytest.raises(MonitorUnavailable):
            mb.evaluate(req, arb.new_nonce())
    finally:
        pa.kill(); pb.kill()


def test_forged_heartbeat_server_rejected(tmp_path):
    """Attacker process on the socket signing with an unpinned key."""
    keys, pins = _world()
    sock_path = str(tmp_path / "evil.sock")
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path); srv.listen(1)
    evil = Ed25519Signer("monitor-b", keys["evil"][0])

    def serve_once():
        conn, _ = srv.accept()
        with conn:
            data = conn.recv(65536)
            req = json.loads(data)
            tok = evil.sign({"kind": "monitor_heartbeat",
                             "monitor_id": "monitor-b", "seq": 1,
                             "nonce": req["nonce"],
                             "issued_at": int(time.time())})
            conn.sendall((json.dumps({"heartbeat": tok}) + "\n").encode())
    threading.Thread(target=serve_once, daemon=True).start()
    with pytest.raises(MonitorUnavailable, match="forged"):
        RemoteMonitor("monitor-b", sock_path, pins).heartbeat()
    srv.close()


def test_monitor_disagreement_halts(tmp_path):
    keys, pins = _world()
    state, agent_id = _registry_state(tmp_path, keys, pins)
    pa, sa = _spawn_monitor(tmp_path, "rule", "monitor-a", keys,
                            _pin_cfg(keys), state)
    # Behavior monitor with zero velocity budget DENYs everything.
    pb, sb = _spawn_monitor(tmp_path, "behavior", "monitor-b", keys,
                            _pin_cfg(keys), state, max_per_minute=0)
    try:
        ma = RemoteMonitor("monitor-a", sa, pins)
        mb = RemoteMonitor("monitor-b", sb, pins)
        req = ActionRequest(agent_id, SCOPE, "d" * 64, 2)
        arb = Arbiter(pins, ("monitor-a", "monitor-b"))
        nonce = arb.new_nonce()
        ok, reason = arb.decide(req, nonce,
                                [ma.evaluate(req, nonce),
                                 mb.evaluate(req, nonce)])
        assert not ok and "disagreement" in reason
    finally:
        pa.kill(); pb.kill()


def test_enforce_rejects_inprocess_monitors_and_missing_allowlist(tmp_path):
    keys, pins = _world()
    state, _ = _registry_state(tmp_path, keys, pins)
    rels = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "backend").rglob("*.py")
                  if "__pycache__" not in p.parts)
    manifest = build_manifest(ROOT, rels)
    pin = sign_pin(manifest, Ed25519Signer("release", keys["release"][0]),
                   service=SERVICE,
                   required_paths=["backend/commerce_app_v2.py"])
    base = {"service": SERVICE, "pins": _pin_cfg(keys),
            "registry_state": str(state), "scaffold_root": str(ROOT),
            "scaffold_pin": pin,
            "monitor_a": {"id": "monitor-a", "private_key":
                          base64.b64encode(keys["monitor-a"][0]).decode()},
            "monitor_b": {"id": "monitor-b", "private_key":
                          base64.b64encode(keys["monitor-b"][0]).decode()}}
    for cfg, match in [
            (base, "allowlist required"),
            ({**base, "registration_issuers": ["issuer"],
              "scaffold_issuers": ["release"]}, "separate processes|forbidden"),
            ({**base, "registration_issuers": ["monitor-a"],
              "scaffold_issuers": ["release"]}, "disjoint"),
            ({**base, "registration_issuers": ["ghost"],
              "scaffold_issuers": ["release"]}, "unpinned")]:
        path = tmp_path / "cfg.json"; path.write_text(json.dumps(cfg))
        env = {"AGENT_CONTROL_MODE": "enforce",
               "AGENT_CONTROL_CONFIG": str(path)}
        with pytest.raises(WiringError, match=match):
            build_from_env(service=SERVICE, scaffold_root=ROOT, env=env)
