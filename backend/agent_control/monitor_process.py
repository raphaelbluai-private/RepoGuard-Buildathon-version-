"""RT-08 process separation: each monitor runs as its OWN process.

    python -m agent_control.monitor_process --role rule \
        --config /etc/repoguard/monitor-a.json --socket /run/rg/mon-a.sock
    python -m agent_control.monitor_process --role behavior \
        --config /etc/repoguard/monitor-b.json --socket /run/rg/mon-b.sock

Monitor config (held ONLY by that monitor process, never by the service):
{
  "monitor_id": "monitor-a",
  "private_key": "<b64 raw32 Ed25519>",
  "pins": {"<issuer_id>": {"kind": "ed25519", "public_key": "<b64 raw32>"}},
  "registry_state": "/path/registry.json",      // rule role only
  "max_per_minute": 60, "max_payload_bytes": 1000000   // behavior only
}

Protocol: newline-delimited JSON over a Unix socket (0600).
  {"op": "heartbeat", "nonce": "<hex>"}
      -> {"heartbeat": "<signed token: kind/monitor_id/seq/nonce/issued_at>"}
  {"op": "evaluate", "nonce": ..., "agent_id": ..., "scope": ...,
   "scaffold_digest": ..., "payload_bytes": N}
      -> {"verdict": "<signed monitor_verdict token>"}

The service side (RemoteMonitor) holds NO monitor private key. It verifies
heartbeats against pinned keys + the monitor allowlist, requires a
monotonic sequence (replayed heartbeat rejected), a fresh timestamp, and
the echoed nonce. Silence (timeout/refused), forgery, disagreement, or a
stale/replayed heartbeat all HALT in the gate — fail-closed.

Honest limit: separate processes on one host stop a service-process
compromise from minting verdicts, but host/root compromise still defeats
both. Separate hosts + witness remain the live-deployment ruling; this
module is the code separation that ruling would deploy, not the deploy.
"""
from __future__ import annotations
import argparse, base64, json, os, secrets, socket, sys, time
from pathlib import Path

from .monitors import ActionRequest, BehaviorMonitor, RuleMonitor
from .registry import Registry
from .signing import Ed25519Signer, PinnedIssuers, SignError

HEARTBEAT_MAX_AGE = 30  # seconds
DEFAULT_TIMEOUT = 2.0   # seconds; silence past this = HALT


class MonitorUnavailable(RuntimeError):
    pass


def _pins_from_cfg(cfg: dict) -> PinnedIssuers:
    pins = {}
    for issuer, spec in (cfg.get("pins") or {}).items():
        if spec.get("kind") != "ed25519":
            raise MonitorUnavailable(
                f"pin {issuer!r}: monitor processes require ed25519 pins")
        pins[issuer] = ("ed25519", base64.b64decode(spec["public_key"],
                                                    validate=True))
    if not pins:
        raise MonitorUnavailable("monitor config has no pins")
    return PinnedIssuers(pins)


def build_monitor(role: str, cfg: dict):
    """Construct the in-process monitor object for THIS process only."""
    monitor_id = cfg.get("monitor_id")
    priv = cfg.get("private_key")
    if not monitor_id or not priv:
        raise MonitorUnavailable("monitor config requires monitor_id + private_key")
    signer = Ed25519Signer(monitor_id, base64.b64decode(priv, validate=True))
    pins = _pins_from_cfg(cfg)
    if monitor_id not in pins.issuer_ids:
        raise MonitorUnavailable(f"monitor {monitor_id!r} has no pinned key")
    if role == "rule":
        state = cfg.get("registry_state")
        if not state or not Path(state).is_file():
            raise MonitorUnavailable("rule monitor requires registry_state file")
        registry = Registry.load(state, pins)
        return RuleMonitor(registry, signer), signer, pins, state
    if role == "behavior":
        mon = BehaviorMonitor(
            signer,
            max_per_minute=int(cfg.get("max_per_minute", 60)),
            max_payload_bytes=int(cfg.get("max_payload_bytes", 1_000_000)))
        return mon, signer, pins, None
    raise MonitorUnavailable(f"unknown monitor role {role!r}")


def serve(role: str, cfg: dict, socket_path: str) -> None:  # pragma: no cover
    monitor, signer, pins, state = build_monitor(role, cfg)
    state_mtime = Path(state).stat().st_mtime if state else None
    seq = int(time.time() * 1000)  # epoch-seeded: monotonic across restarts
    path = Path(socket_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    os.chmod(path, 0o600)
    srv.listen(16)
    while True:
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            try:
                req = json.loads(buf.decode("utf-8"))
                if req.get("op") == "heartbeat":
                    seq += 1
                    token = signer.sign({
                        "kind": "monitor_heartbeat",
                        "monitor_id": signer.issuer_id, "seq": seq,
                        "nonce": req.get("nonce", ""),
                        "issued_at": int(time.time())})
                    reply = {"heartbeat": token}
                elif req.get("op") == "evaluate":
                    if state:  # pick up revocations without a restart
                        mtime = Path(state).stat().st_mtime
                        if mtime != state_mtime:
                            state_mtime = mtime
                            monitor._registry = Registry.load(state, pins)
                    verdict = monitor.evaluate(ActionRequest(
                        agent_id=req["agent_id"], scope=req["scope"],
                        scaffold_digest=req["scaffold_digest"],
                        payload_bytes=int(req.get("payload_bytes", 0))),
                        req["nonce"])
                    reply = {"verdict": verdict}
                else:
                    reply = {"error": f"unknown op {req.get('op')!r}"}
            except Exception as e:  # never crash the monitor on bad input
                reply = {"error": str(e)}
            conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))


class RemoteMonitor:
    """Service-side client. Holds no monitor key; verifies everything."""

    def __init__(self, monitor_id: str, socket_path: str,
                 pins: PinnedIssuers, *, timeout: float = DEFAULT_TIMEOUT,
                 clock=time.time):
        self.monitor_id = monitor_id
        self._socket_path = socket_path
        self._pins = pins
        self._timeout = timeout
        self._clock = clock
        self._last_seq = 0

    def _call(self, payload: dict) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self._timeout)
                s.connect(self._socket_path)
                s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
        except OSError as e:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} silent/unreachable: {e}") from e
        try:
            reply = json.loads(buf.decode("utf-8"))
        except Exception as e:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} garbled reply") from e
        if "error" in reply:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} error: {reply['error']}")
        return reply

    def heartbeat(self) -> dict:
        nonce = secrets.token_hex(16)
        reply = self._call({"op": "heartbeat", "nonce": nonce})
        token = reply.get("heartbeat")
        if not token:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} heartbeat missing (silence)")
        try:
            hb = self._pins.verify(token, allowed_issuers={self.monitor_id})
        except SignError as e:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} heartbeat forged: {e}") from e
        if hb.get("kind") != "monitor_heartbeat" \
                or hb.get("monitor_id") != self.monitor_id:
            raise MonitorUnavailable("heartbeat identity/kind mismatch")
        if hb.get("nonce") != nonce:
            raise MonitorUnavailable("heartbeat nonce mismatch (replay?)")
        if abs(self._clock() - hb.get("issued_at", 0)) > HEARTBEAT_MAX_AGE:
            raise MonitorUnavailable("heartbeat stale")
        seq = hb.get("seq", 0)
        if not isinstance(seq, int) or seq <= self._last_seq:
            raise MonitorUnavailable("heartbeat sequence replay/rollback")
        self._last_seq = seq
        return hb

    def evaluate(self, req: ActionRequest, nonce: str) -> str:
        reply = self._call({
            "op": "evaluate", "nonce": nonce, "agent_id": req.agent_id,
            "scope": req.scope, "scaffold_digest": req.scaffold_digest,
            "payload_bytes": req.payload_bytes})
        verdict = reply.get("verdict")
        if not verdict:
            raise MonitorUnavailable(
                f"monitor {self.monitor_id} verdict missing (silence)")
        return verdict  # Arbiter verifies signature/binding/freshness


def main(argv=None) -> int:  # pragma: no cover
    ap = argparse.ArgumentParser(prog="agent_control.monitor_process")
    ap.add_argument("--role", choices=("rule", "behavior"), required=True)
    ap.add_argument("--config", required=True)
    ap.add_argument("--socket", required=True)
    args = ap.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    serve(args.role, cfg, args.socket)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
