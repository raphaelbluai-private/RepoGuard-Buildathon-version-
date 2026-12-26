"""Agent control: RT-01 registry, RT-03 scaffold pin, RT-08 dual monitors.
Wired branch-only into LUCIENCE/RepoGuard; mode off by default."""
from .canonical import canonical_bytes, parse_strict, CanonicalError
from .signing import (HmacSigner, Ed25519Signer, PinnedIssuers, SignError,
                      sign_request, verify_request_signature)
from .monitor_process import RemoteMonitor, MonitorUnavailable
from .registry import Registry, RegistryError
from .scaffold import build_manifest, sign_pin, ScaffoldPin, ScaffoldError
from .monitors import ActionRequest, RuleMonitor, BehaviorMonitor, Arbiter
from .gate import AgentControlGate
from .wiring import build_from_env, WiringError

__all__ = [n for n in dir() if not n.startswith("_")]
