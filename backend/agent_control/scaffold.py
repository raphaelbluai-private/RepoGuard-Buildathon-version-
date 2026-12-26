"""RT-03: scaffold integrity pin. The agent's own code — including the
monitor hooks — is hashed into a manifest; the manifest root is signed by a
pinned issuer at build/release time. At startup and on every gate check the
live tree must match the pin exactly: modified, added, removed, or
symlinked files all fail closed. A scaffold that disables its monitor
changes the digest and halts instead of running unmonitored.

Honest limits: this detects tampering, it does not prevent a privileged
attacker with write access + issuer key, and there is a check/use race if
the tree is writable at runtime. Production wiring must mount the scaffold
read-only and distribute the signed pin out-of-band (see WIRING.md).
"""
from __future__ import annotations
import hashlib, os
from pathlib import Path
from .canonical import canonical_bytes
from .signing import PinnedIssuers, Signer

class ScaffoldError(ValueError):
    pass

def build_manifest(root: Path, rel_paths: list[str]) -> dict:
    files = {}
    for rel in sorted(rel_paths):
        p = root / rel
        if p.is_symlink():
            raise ScaffoldError(f"symlink in scaffold: {rel}")
        if not p.is_file():
            raise ScaffoldError(f"scaffold file missing: {rel}")
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    manifest = {"kind": "scaffold_manifest", "files": files}
    manifest["root_digest"] = hashlib.sha256(canonical_bytes(
        {"files": files})).hexdigest()
    return manifest

def sign_pin(manifest: dict, signer: Signer, *, service: str,
             required_paths: list[str], pin_version: int = 1) -> str:
    """Release-time: issuer signs the pin. required_paths are the monitor /
    gate hooks that must be inside the manifest — a pin without them is
    invalid even if correctly signed. pin_version is monotonic; verifiers
    reject pins below their floor so an old signed pin cannot roll the
    scaffold back to a vulnerable build."""
    missing = [r for r in required_paths if r not in manifest["files"]]
    if missing:
        raise ScaffoldError(f"monitor hooks not in manifest: {missing}")
    return signer.sign({"kind": "scaffold_pin", "service": service,
                        "pin_version": pin_version,
                        "root_digest": manifest["root_digest"],
                        "files": manifest["files"],
                        "required_paths": sorted(required_paths)})

class ScaffoldPin:
    def __init__(self, pin_token: str, pins: PinnedIssuers, *, service: str,
                 min_pin_version: int = 1, allowed_issuers=None):
        p = pins.verify(pin_token, allowed_issuers=allowed_issuers)
        if p.get("kind") != "scaffold_pin" or p.get("service") != service:
            raise ScaffoldError("pin kind/service mismatch")
        if p.get("pin_version", 0) < min_pin_version:
            raise ScaffoldError("pin rollback: version below floor")
        missing = [r for r in p["required_paths"] if r not in p["files"]]
        if missing:
            raise ScaffoldError(f"pin lacks monitor hooks: {missing}")
        expect = hashlib.sha256(canonical_bytes(
            {"files": p["files"]})).hexdigest()
        if expect != p["root_digest"]:
            raise ScaffoldError("pin root digest does not match file list")
        self.root_digest = p["root_digest"]
        self._files: dict[str, str] = p["files"]

    def verify_tree(self, root: Path) -> tuple[bool, str]:
        for rel, digest in sorted(self._files.items()):
            p = root / rel
            if p.is_symlink():
                return False, f"scaffold symlink: {rel}"
            if not p.is_file():
                return False, f"scaffold file removed: {rel} (monitor tamper?)"
            if hashlib.sha256(p.read_bytes()).hexdigest() != digest:
                return False, f"scaffold file modified: {rel}"
        # Added files: any unpinned code file anywhere under a pinned
        # directory (recursive; .py/.pth/.so all execute) is a rogue
        # module until proven otherwise.
        pinned_dirs = {str(Path(r).parent) for r in self._files}
        for d in pinned_dirs:
            base = root / d
            if not base.is_dir():
                continue
            for dirpath, _dirs, names in os.walk(base):
                _dirs[:] = [d for d in _dirs if d != "__pycache__"]
                for entry in sorted(names):
                    full = Path(dirpath) / entry
                    rel = str(full.relative_to(root))
                    if rel not in self._files and \
                            full.suffix in (".py", ".pth", ".so", ".pyc"):
                        return False, f"unpinned module added: {rel}"
        return True, "ok"
