"""Spec 3: known binaries don't force INCONCLUSIVE; fix plan never upgrades verdict."""
from __future__ import annotations

import base64
import io
import pathlib
import tarfile

import scanner
from file_classification import (
    BINARY_KNOWN, BINARY_UNKNOWN, EMBEDDED, EXECUTABLE, TEXT,
    classify_content, new_coverage, record_binary,
)
from provider_scanner import scan_snapshot

CLEAN = {
    "README.md": "# demo\n## Install\nnpm install\n## Usage\nnpm start\n",
    "package.json": '{"scripts": {"build": "vite build", "start": "node server.js"}}',
    "package-lock.json": "{}",
}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32 + b"IEND\xaeB`\x82"


def _coverage(text=3, examined=3, **extra):
    cov = new_coverage(text + len(extra.pop("binary_files", [])))
    cov.update({"files_examined": examined, "text_total": text, **extra})
    return cov


def _tarball(monkeypatch, files: dict[str, bytes]):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, data in files.items():
            info = tarfile.TarInfo(f"repo-main/{path}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    raw = buf.getvalue()

    class Resp:
        status_code = 200
        headers: dict = {}

        def iter_content(self, chunk_size=1):
            yield raw

    monkeypatch.setattr(scanner.requests, "get", lambda *a, **k: Resp())
    return scanner._fetch_via_tarball("acme", "demo", "main")


def test_classification_magic_bytes_not_extension():
    assert classify_content("logo.png", PNG)[0] == BINARY_KNOWN
    assert classify_content("logo.png", b"import os\nos.system('x')\n") == (TEXT, True)
    assert classify_content("logo.png", b"MZ" + b"\x00" * 64)[0] == EXECUTABLE
    assert classify_content("app.wasm", b"\x00asm\x01\x00\x00\x00")[0] == EXECUTABLE
    assert classify_content("data.bin", b"\x01\x02\x00\x03")[0] == BINARY_UNKNOWN
    assert classify_content("logo.png", PNG + b"PK\x03\x04payload")[0] == EMBEDDED
    assert classify_content("icon.svg", b"<svg></svg>")[0] == TEXT


def test_clean_repo_with_logo_earns_safe_with_binary_listed(monkeypatch):
    files = {p: c.encode() for p, c in CLEAN.items()}
    files["assets/logo.png"] = PNG
    file_map, seen, cov = _tarball(monkeypatch, files)
    assert cov["text_total"] == 3 and cov["files_examined"] == 3
    assert cov["binary_files"] == ["assets/logo.png"]
    assert scanner.coverage_is_complete(cov) is True
    result = scan_snapshot({"provider": "generic_git", "file_map": file_map, "coverage": cov})
    assert result["status"] == "SAFE_TO_SHIP"
    assert "not code-scanned" in result["coverage_note"]
    assert "assets/logo.png" in result["coverage_note"]


def test_clean_plus_logo_plus_vulnerable_py_is_not_clean(monkeypatch):
    files = {p: c.encode() for p, c in CLEAN.items()}
    files["logo.png"] = PNG
    files[".env"] = b"API_KEY=sk-" + b"a" * 30
    file_map, seen, cov = _tarball(monkeypatch, files)
    result = scan_snapshot({"provider": "generic_git", "file_map": file_map, "coverage": cov})
    assert result["status"] in {"NEEDS_REVIEW", "SHIP_BLOCKED"}


def test_renamed_script_as_png_is_scanned_as_text(monkeypatch):
    files = {p: c.encode() for p, c in CLEAN.items()}
    files["logo.png"] = b"API_KEY = 'sk-" + b"b" * 30 + b"'\n"
    file_map, seen, cov = _tarball(monkeypatch, files)
    assert "logo.png" in file_map
    assert cov["extension_mismatches"] == ["logo.png"]
    result = scan_snapshot({"provider": "generic_git", "file_map": file_map, "coverage": cov})
    assert result["status"] != "SAFE_TO_SHIP"
    assert any(f["file"] == "logo.png" for f in result["findings"])


def test_svg_with_script_flagged():
    files = {**CLEAN, "icon.svg": '<svg onload="alert(1)"></svg>'}
    cov = _coverage(text=4, examined=4)
    result = scan_snapshot({"provider": "generic_git", "file_map": files, "coverage": cov})
    assert any(f["ruleId"] == "SVG_SCRIPT" for f in result["findings"])
    assert result["status"] != "SAFE_TO_SHIP"


def test_only_images_is_no_examinable_never_clean(monkeypatch):
    file_map, seen, cov = _tarball(monkeypatch, {"logo.png": PNG, "hero.jpg": b"\xff\xd8\xff" + b"\x00" * 16 + b"\xff\xd9"})
    assert cov["files_examined"] == 0 and len(cov["binary_files"]) == 2
    result = scan_snapshot({"provider": "generic_git", "file_map": file_map, "coverage": cov})
    assert result["ok"] is False and result["error"] == "NO_EXAMINABLE_FILES"


def test_executable_and_unknown_binaries_stay_inconclusive():
    for key in ("executable_binaries", "unknown_binaries", "embedded_payload_files"):
        cov = _coverage(**{key: ["evil.exe"]})
        assert scanner.coverage_is_complete(cov) is False
        assert scanner.derive_status_with_coverage(100, [], cov) == "INCONCLUSIVE"
        assert "evil.exe" in scanner.describe_inconclusive("INCONCLUSIVE", cov)


def test_truncated_text_with_logo_still_inconclusive():
    cov = _coverage(text=9, examined=3, truncated=True, binary_files=["logo.png"])
    assert scanner.derive_status_with_coverage(100, [], cov) == "INCONCLUSIVE"


def test_legacy_coverage_without_classification_stays_fail_closed():
    # Old cached coverage: skipped binaries counted, no classification lists.
    cov = {"files_examined": 3, "files_total": 4, "skipped_binary": 1, "truncated": False}
    assert scanner.coverage_is_complete(cov) is False


def test_warroom_fix_plan_cannot_upgrade_real_verdict():
    src = (pathlib.Path(__file__).resolve().parents[2]
           / "artifacts/repoguard/src/components/WarRoom.tsx").read_text()
    # READY TO SHIP is reachable only via the seeded sample demo.
    assert "const showsFixed = isSample && fixesApplied;" in src
    assert 'baseGates.map(g => ({ ...g, state: "pass"' not in src
    assert "verdict unchanged until rescan" in src
    assert "realScan.coverage_note" in src
