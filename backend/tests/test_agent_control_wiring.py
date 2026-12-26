"""RT-01/03/08 canonical wiring attacks (RepoGuard)."""

import base64, json, os, subprocess, sys
from pathlib import Path
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from agent_control.registry import Registry
from agent_control.scaffold import build_manifest, sign_pin
from agent_control.signing import Ed25519Signer, PinnedIssuers
from agent_control.wiring import WiringError, build_from_env

SERVICE = "repoguard"
SCOPE = "repoguard:scan"
REQUIRED = ['backend/commerce_app_v2.py', 'backend/agent_control/fastapi_adapter.py', 'backend/agent_control/gate.py']


def _key():
    priv = Ed25519PrivateKey.generate()
    raw_priv = priv.private_bytes(serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw, serialization.NoEncryption())
    raw_pub = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return raw_priv, raw_pub


def _setup(tmp_path, *, mode="enforce", pin_kind="ed25519"):
    keys = {name: _key() for name in ("issuer", "monitor-a", "monitor-b")}
    pins = {name: ("ed25519", pub) for name, (_, pub) in keys.items()}
    pinned = PinnedIssuers(pins)
    issuer = Ed25519Signer("issuer", keys["issuer"][0])
    # scaffold manifest over every .py in the pinned tree
    rels = sorted(str(p.relative_to(ROOT)) for p in
                  (ROOT / "backend").rglob("*.py")
                  if "__pycache__" not in p.parts)
    manifest = build_manifest(ROOT, rels)
    pin_token = sign_pin(manifest, issuer, service=SERVICE,
                         required_paths=REQUIRED, pin_version=1)
    registry = Registry(pinned)
    payload = registry.registration_payload(
        owner="Ops", purpose="wiring test", scopes=[SCOPE],
        scaffold_digest=manifest["root_digest"], ttl_seconds=3600)
    token = issuer.sign(payload)
    registry.register(token)
    state = tmp_path / "registry.json"; registry.save(state)
    pin_cfg = {name: {"kind": "ed25519",
                       "public_key": base64.b64encode(pub).decode()}
               for name, (_, pub) in keys.items()}
    if pin_kind == "hmac":
        pin_cfg["issuer"] = {"kind": "hmac",
                             "key": base64.b64encode(b"x" * 32).decode()}
    cfg = {"service": SERVICE, "min_pin_version": 1, "pins": pin_cfg,
           "registry_state": str(state), "scaffold_root": str(ROOT),
           "scaffold_pin": pin_token,
           "monitor_a": {"id": "monitor-a", "private_key":
                         base64.b64encode(keys["monitor-a"][0]).decode()},
           "monitor_b": {"id": "monitor-b", "private_key":
                         base64.b64encode(keys["monitor-b"][0]).decode()}}
    cfg_path = tmp_path / "agent-control.json"
    cfg_path.write_text(json.dumps(cfg))
    env = {**os.environ, "AGENT_CONTROL_MODE": mode,
           "AGENT_CONTROL_CONFIG": str(cfg_path)}
    return env, token, keys, manifest


def _run_child(env, code):
    env = {**env, "PYTHONPATH": str(ROOT) + os.pathsep
           + str(ROOT / "backend") + os.pathsep + env.get("PYTHONPATH", "")}
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr[-3000:]
    return json.loads(r.stdout.strip().splitlines()[-1])

CHILD = '\nfrom fastapi.testclient import TestClient\nfrom commerce_app_v2 import app\nc = TestClient(app, raise_server_exceptions=False)\nout = {\n "health": c.get("/v1/health").status_code,\n "no_token": c.post("/v1/repoguard/scan", json={}).status_code,\n "good": c.post("/v1/repoguard/scan", json={},\n                headers={"X-Agent-Token": TOKEN}).status_code,\n "forged": c.post("/v1/repoguard/scan", json={},\n                  headers={"X-Agent-Token": FORGED}).status_code,\n "verdict_replay": c.post("/v1/repoguard/scan", json={},\n                  headers={"X-Agent-Token": VERDICT}).status_code,\n "legacy_no_token": c.post("/api/scan", json={}).status_code,\n}\nimport json; print(json.dumps(out))\n'


def _tokens(token, keys):
    attacker_priv, _ = _key()
    forged = Ed25519Signer("issuer", attacker_priv).sign(
        {"kind": "agent_registration", "agent_id": "agt_rogue",
         "expires_at": 9999999999})
    verdict = Ed25519Signer("monitor-a", keys["monitor-a"][0]).sign(
        {"kind": "monitor_verdict", "monitor_id": "monitor-a",
         "agent_id": "agt_whatever", "scope": SCOPE, "decision": "ALLOW",
         "expires_at": 9999999999})
    return forged, verdict


def test_enforce_halts_unregistered_forged_and_verdict_replay(tmp_path):
    env, token, keys, _ = _setup(tmp_path)
    forged, verdict = _tokens(token, keys)
    code = ("TOKEN=%r\nFORGED=%r\nVERDICT=%r\n" % (token, forged, verdict)
            + CHILD)
    out = _run_child(env, code)
    assert out["health"] == 200
    assert out["no_token"] == 403, out
    assert out["forged"] == 403, out
    assert out["verdict_replay"] == 403, out  # token-type confusion
    assert out["good"] != 403, out  # registered agent passes the gate
    for k, v in out.items():
        if k.endswith("no_token") and k != "no_token":
            assert v == 403, (k, out)


def test_shadow_never_blocks(tmp_path):
    env, token, keys, _ = _setup(tmp_path, mode="shadow")
    forged, verdict = _tokens(token, keys)
    code = ("TOKEN=%r\nFORGED=%r\nVERDICT=%r\n" % (token, forged, verdict)
            + CHILD)
    out = _run_child(env, code)
    assert out["no_token"] != 403, out


def test_off_by_default(tmp_path):
    assert build_from_env(service=SERVICE, scaffold_root=ROOT, env={}) is None
    with pytest.raises(WiringError):
        build_from_env(service=SERVICE, scaffold_root=ROOT,
                       env={"AGENT_CONTROL_MODE": "enforce"})


def test_enforce_rejects_hmac_pin(tmp_path):
    env, *_ = _setup(tmp_path, pin_kind="hmac")
    with pytest.raises(WiringError, match="ed25519"):
        build_from_env(service=SERVICE, scaffold_root=ROOT, env=env)
