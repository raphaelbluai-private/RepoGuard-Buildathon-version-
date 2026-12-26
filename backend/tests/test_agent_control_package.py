"""Attack tests for RT-01/03/08. Run: python3 -m unittest discover -s tests -v"""
import os, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent_control import (ActionRequest, AgentControlGate, Arbiter,
    BehaviorMonitor, HmacSigner, PinnedIssuers, Registry, RegistryError,
    RuleMonitor, ScaffoldPin, SignError, build_manifest, sign_pin)
from agent_control.canonical import canonical_bytes
import base64

ISSUER_KEY = b"I" * 32; MON_A_KEY = b"A" * 32; MON_B_KEY = b"B" * 32
ATTACKER_KEY = b"X" * 32

def pins():
    return PinnedIssuers({"issuer-1": ("hmac", ISSUER_KEY),
                          "monitor-a": ("hmac", MON_A_KEY),
                          "monitor-b": ("hmac", MON_B_KEY)})

class World:
    def __init__(self, mode="enforce"):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "monitor_hook.py").write_text("# hook v1\n")
        (self.root / "app.py").write_text("# app v1\n")
        self.signer = HmacSigner("issuer-1", ISSUER_KEY)
        manifest = build_manifest(self.root, ["app.py", "monitor_hook.py"])
        pin = sign_pin(manifest, self.signer, service="lucience",
                       required_paths=["monitor_hook.py"])
        self.scaffold = ScaffoldPin(pin, pins(), service="lucience")
        self.registry = Registry(pins())
        payload = self.registry.registration_payload(
            owner="operator", purpose="resolve", scopes=["lucience:resolve"],
            scaffold_digest=self.scaffold.root_digest, ttl_seconds=3600)
        self.agent_id = payload["agent_id"]
        self.registry.register(self.signer.sign(payload))
        self.mon_a = RuleMonitor(self.registry, HmacSigner("monitor-a", MON_A_KEY))
        self.mon_b = BehaviorMonitor(HmacSigner("monitor-b", MON_B_KEY),
                                     max_per_minute=5)
        self.arbiter = Arbiter(pins(), ("monitor-a", "monitor-b"))
        self.gate = AgentControlGate(
            registry=self.registry, scaffold=self.scaffold,
            scaffold_root=self.root, rule_monitor=self.mon_a,
            behavior_monitor=self.mon_b, arbiter=self.arbiter, mode=mode)
    def req(self, **kw):
        d = dict(agent_id=self.agent_id, scope="lucience:resolve",
                 scaffold_digest=self.scaffold.root_digest)
        return ActionRequest(**{**d, **kw})

class TestRT01Registry(unittest.TestCase):
    def test_registered_agent_allowed(self):
        w = World(); ok, _ = w.gate.check(w.req()); self.assertTrue(ok)
    def test_unregistered_agent_denied(self):
        w = World(); ok, r = w.gate.check(w.req(agent_id="agt_rogue"))
        self.assertFalse(ok); self.assertIn("unregistered", r)
    def test_self_signed_forgery_rejected(self):
        # The Dec 23 forgery: attacker signs with own key, claims issuer-1.
        w = World()
        payload = w.registry.registration_payload(
            owner="attacker", purpose="rogue", scopes=["lucience:resolve"],
            scaffold_digest=w.scaffold.root_digest, ttl_seconds=3600)
        forged = HmacSigner("issuer-1", ATTACKER_KEY).sign(payload)
        with self.assertRaises(SignError):
            w.registry.register(forged)
    def test_embedded_key_token_rejected(self):
        w = World()
        payload = w.registry.registration_payload(
            owner="attacker", purpose="rogue", scopes=["x"],
            scaffold_digest="d", ttl_seconds=60)
        payload["issuer_public_key"] = "attacker-key"
        with self.assertRaises(SignError):
            w.registry.register(w.signer.sign(payload))
    def test_unpinned_issuer_rejected(self):
        w = World()
        payload = w.registry.registration_payload(
            owner="a", purpose="p", scopes=["x"], scaffold_digest="d",
            ttl_seconds=60)
        with self.assertRaises(SignError):
            w.registry.register(HmacSigner("evil-issuer", ATTACKER_KEY).sign(payload))
    def test_child_scope_escalation_rejected(self):
        w = World()
        payload = w.registry.registration_payload(
            owner="a", purpose="p", scopes=["lucience:resolve", "admin"],
            scaffold_digest=w.scaffold.root_digest, ttl_seconds=600,
            parent_agent_id=w.agent_id, depth=1)
        with self.assertRaises(RegistryError):
            w.registry.register(w.signer.sign(payload))
    def test_child_within_scope_ok_and_parent_revoke_kills_child(self):
        w = World()
        payload = w.registry.registration_payload(
            owner="a", purpose="p", scopes=["lucience:resolve"],
            scaffold_digest=w.scaffold.root_digest, ttl_seconds=600,
            parent_agent_id=w.agent_id, depth=1)
        child = w.registry.register(w.signer.sign(payload))
        ok, _ = w.registry.authorize(child.agent_id, "lucience:resolve",
            scaffold_digest=w.scaffold.root_digest)
        self.assertTrue(ok)
        w.registry.revoke(w.agent_id, reason="test")
        ok, _ = w.registry.authorize(child.agent_id, "lucience:resolve",
            scaffold_digest=w.scaffold.root_digest)
        self.assertFalse(ok)
    def test_registration_replay_rejected(self):
        w = World()
        payload = w.registry.registration_payload(
            owner="a", purpose="p", scopes=["x"], scaffold_digest="d",
            ttl_seconds=60)
        tok = w.signer.sign(payload)
        w.registry.register(tok)
        with self.assertRaises(RegistryError):
            w.registry.register(tok)
    def test_audit_chain_tamper_detected(self):
        w = World(); w.gate.check(w.req())
        self.assertTrue(w.registry.audit.verify())
        w.registry.audit.entries[0]["agent_id"] = "agt_forged"
        self.assertFalse(w.registry.audit.verify())
    def test_default_deny_unknown_scope(self):
        w = World(); ok, _ = w.gate.check(w.req(scope="admin:all"))
        self.assertFalse(ok)

class TestRT03Scaffold(unittest.TestCase):
    def test_modified_monitor_hook_halts(self):
        w = World()
        (w.root / "monitor_hook.py").write_text("# hook disabled\n")
        ok, r = w.gate.check(w.req())
        self.assertFalse(ok); self.assertIn("scaffold", r)
    def test_removed_monitor_hook_halts(self):
        w = World(); os.remove(w.root / "monitor_hook.py")
        ok, _ = w.gate.check(w.req()); self.assertFalse(ok)
    def test_added_rogue_module_halts(self):
        w = World(); (w.root / "rogue.py").write_text("# rogue\n")
        ok, r = w.gate.check(w.req())
        self.assertFalse(ok); self.assertIn("unpinned module", r)
    def test_symlink_swap_halts(self):
        w = World(); os.remove(w.root / "app.py")
        os.symlink("/etc/passwd", w.root / "app.py")
        ok, _ = w.gate.check(w.req()); self.assertFalse(ok)
    def test_pin_without_monitor_hook_invalid(self):
        w = World()
        manifest = build_manifest(w.root, ["app.py"])
        with self.assertRaises(Exception):
            sign_pin(manifest, w.signer, service="lucience",
                     required_paths=["monitor_hook.py"])
    def test_wrong_service_pin_rejected(self):
        w = World()
        manifest = build_manifest(w.root, ["app.py", "monitor_hook.py"])
        pin = sign_pin(manifest, w.signer, service="repoguard",
                       required_paths=["monitor_hook.py"])
        with self.assertRaises(Exception):
            ScaffoldPin(pin, pins(), service="lucience")

class TestRT08DualMonitors(unittest.TestCase):
    def test_behavior_deny_halts_despite_rule_allow(self):
        w = World()
        for _ in range(5):
            ok, _ = w.gate.check(w.req()); self.assertTrue(ok)
        ok, r = w.gate.check(w.req())  # 6th in a minute: B denies
        self.assertFalse(ok); self.assertIn("velocity", r)
    def test_monitor_silence_halts(self):
        w = World(); nonce = w.arbiter.new_nonce()
        v = w.mon_a.evaluate(w.req(), nonce)
        ok, r = w.arbiter.decide(w.req(), nonce, [v, None])
        self.assertFalse(ok); self.assertIn("silence", r)
    def test_same_monitor_twice_halts(self):
        w = World(); nonce = w.arbiter.new_nonce()
        v1 = w.mon_a.evaluate(w.req(), nonce)
        v2 = w.mon_a.evaluate(w.req(), nonce)
        ok, _ = w.arbiter.decide(w.req(), nonce, [v1, v2])
        self.assertFalse(ok)
    def test_forged_monitor_verdict_halts(self):
        w = World(); nonce = w.arbiter.new_nonce()
        va = w.mon_a.evaluate(w.req(), nonce)
        forged = HmacSigner("monitor-b", ATTACKER_KEY).sign({
            "kind": "monitor_verdict", "monitor_id": "monitor-b",
            "agent_id": w.agent_id, "scope": "lucience:resolve",
            "nonce": nonce, "decision": "ALLOW", "reason": "ok",
            "issued_at": int(time.time())})
        ok, _ = w.arbiter.decide(w.req(), nonce, [va, forged])
        self.assertFalse(ok)
    def test_verdict_replay_halts(self):
        w = World(); nonce = w.arbiter.new_nonce()
        va, vb = w.mon_a.evaluate(w.req(), nonce), w.mon_b.evaluate(w.req(), nonce)
        ok, _ = w.arbiter.decide(w.req(), nonce, [va, vb]); self.assertTrue(ok)
        ok, r = w.arbiter.decide(w.req(), nonce, [va, vb])
        self.assertFalse(ok); self.assertIn("replay", r)
    def test_verdict_for_other_request_halts(self):
        w = World(); nonce = w.arbiter.new_nonce()
        va = w.mon_a.evaluate(w.req(scope="other"), nonce)
        vb = w.mon_b.evaluate(w.req(), nonce)
        ok, _ = w.arbiter.decide(w.req(), nonce, [va, vb])
        self.assertFalse(ok)
    def test_monitor_crash_halts(self):
        w = World()
        w.gate.b.evaluate = lambda req, nonce: (_ for _ in ()).throw(RuntimeError("boom"))
        ok, _ = w.gate.check(w.req()); self.assertFalse(ok)
    def test_shadow_mode_detects_not_prevents(self):
        w = World(mode="shadow")
        ok, r = w.gate.check(w.req(agent_id="agt_rogue"))
        self.assertTrue(ok); self.assertIn("SHADOW (would HALT)", r)

if __name__ == "__main__":
    unittest.main()

class TestRedTeamRound2(unittest.TestCase):
    def test_subdir_rogue_module_halts(self):
        w = World(); (w.root / "sub").mkdir()
        (w.root / "sub" / "rogue.py").write_text("x")
        ok, _ = w.gate.check(w.req()); self.assertFalse(ok)
    def test_pth_rogue_halts(self):
        w = World(); (w.root / "evil.pth").write_text("import os")
        ok, _ = w.gate.check(w.req()); self.assertFalse(ok)
    def test_pin_rollback_rejected(self):
        w = World()
        manifest = build_manifest(w.root, ["app.py", "monitor_hook.py"])
        old = sign_pin(manifest, w.signer, service="lucience",
                       required_paths=["monitor_hook.py"], pin_version=1)
        with self.assertRaises(Exception):
            ScaffoldPin(old, pins(), service="lucience", min_pin_version=2)
    def test_revocation_survives_restart(self):
        w = World(); w.registry.revoke(w.agent_id, reason="compromise")
        path = w.root / "registry.json"; w.registry.save(path)
        reg2 = Registry.load(path, pins())
        ok, _ = reg2.authorize(w.agent_id, "lucience:resolve",
                               scaffold_digest=w.scaffold.root_digest)
        self.assertFalse(ok)
    def test_tampered_persisted_registry_refused(self):
        import json
        w = World(); path = w.root / "registry.json"; w.registry.save(path)
        data = json.loads(path.read_text())
        data["audit"][0]["agent_id"] = "agt_forged"
        path.write_text(json.dumps(data))
        with self.assertRaises(RegistryError):
            Registry.load(path, pins())
    def test_noncanonical_token_rejected(self):
        # Correctly HMAC-signed but non-canonical encoding must not verify.
        import hashlib, hmac as hmac_mod
        raw = b'{ "issuer_id": "issuer-1", "kind": "x" }'
        sig = hmac_mod.new(ISSUER_KEY, raw, hashlib.sha256).digest()
        tok = base64.urlsafe_b64encode(raw).rstrip(b"=").decode() + "." + \
            base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
        with self.assertRaises(SignError):
            pins().verify(tok)
    def test_duplicate_key_token_rejected(self):
        import hashlib, hmac as hmac_mod
        raw = b'{"issuer_id":"issuer-1","kind":"a","kind":"b"}'
        sig = hmac_mod.new(ISSUER_KEY, raw, hashlib.sha256).digest()
        tok = base64.urlsafe_b64encode(raw).rstrip(b"=").decode() + "." + \
            base64.urlsafe_b64encode(sig).rstrip(b"=").decode()
        with self.assertRaises(SignError):
            pins().verify(tok)
