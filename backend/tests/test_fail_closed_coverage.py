"""Fail-closed coverage: unread or unreported files never look like a pass."""
from __future__ import annotations

import base64

import pytest

import app
import commercial
import persistent_scan_cache
import scanner
from provider_scanner import scan_snapshot

CLEAN = {
    "README.md": "# demo\n## Install\nnpm install\n## Usage\nnpm start\n",
    "package.json": '{"scripts": {"build": "vite build", "start": "node server.js"}}',
    "package-lock.json": "{}",
}
FULL = {"files_examined": 3, "files_total": 3, "truncated": False}


def _gates(result):
    return {g["id"]: g for g in result["gates"]}


@pytest.mark.parametrize("coverage", [
    None, {}, [], "full",
    {"files_examined": 3},
    {"files_examined": 3, "files_total": "unknown"},
    {"files_examined": 3, "files_total": 3, "truncated": True},
    {"files_examined": 3, "files_total": 3, "fetch_failed": 1},
    {"files_examined": 2, "files_total": 3},
    {"files_examined": 0, "files_total": 0},
])
def test_clean_result_without_proven_coverage_is_never_safe(coverage):
    assert scanner.coverage_is_complete(coverage) is False
    assert scanner.derive_status_with_coverage(100, [], coverage) == "INCONCLUSIVE"


def test_complete_coverage_still_earns_safe():
    result = scan_snapshot({"provider": "generic_git", "file_map": CLEAN, "coverage": dict(FULL)})
    assert result["status"] == "SAFE_TO_SHIP"
    assert result["inconclusive_reason"] is None
    assert _gates(result)["g1"]["state"] == "pass"


def test_real_findings_still_block_on_partial_coverage():
    files = {**CLEAN, ".env": "API_KEY=1"}
    result = scan_snapshot({"provider": "generic_git", "file_map": files,
                            "coverage": {"files_examined": 4, "files_total": 9, "truncated": True}})
    assert result["status"] in {"NEEDS_REVIEW", "SHIP_BLOCKED"}
    assert _gates(result)["g1"]["state"] == "fail"


def test_source_that_omits_coverage_is_inconclusive():
    result = scan_snapshot({"provider": "generic_git", "file_map": CLEAN})
    assert result["status"] == "INCONCLUSIVE"
    assert "did not report" in result["inconclusive_reason"]
    assert _gates(result)["g1"]["detail"] == "Not proven: scan coverage was not reported"


def test_checklist_does_not_pass_absence_claims_on_partial_scan():
    result = scan_snapshot({"provider": "generic_git", "file_map": CLEAN, "coverage": {
        "files_examined": 3, "files_total": 9, "truncated": True, "fetch_failed": 6}})
    gates = _gates(result)
    for gate_id in ("g1", "g2", "g5", "g6"):
        assert gates[gate_id]["state"] == "warning", gate_id
        assert gates[gate_id]["detail"] == "Not proven: 3 of 9 files examined"
    for gate_id in ("g3", "g4", "g7"):  # these passed on evidence that was read
        assert gates[gate_id]["state"] == "pass", gate_id


class _Response:
    headers: dict = {}
    text = ""

    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def _github(monkeypatch, failing=()):
    files = {**CLEAN, ".env": "API_KEY=super-secret"}

    def get(url, token=None):
        if url.endswith("/repos/acme/demo"):
            return _Response(200, {"default_branch": "main"})
        if "/branches/" in url:
            return _Response(200, {"commit": {"sha": "abc"}})
        if "/git/trees/" in url:
            return _Response(200, {"tree": [{"type": "blob", "path": p, "size": len(c)} for p, c in files.items()]})
        path = url.split("/contents/")[1].split("?")[0]
        if path in failing or path not in files:
            return _Response(500 if path in failing else 404)
        return _Response(200, {"encoding": "base64", "content": base64.b64encode(files[path].encode()).decode()})

    monkeypatch.setattr(scanner, "_gh_get", get)
    monkeypatch.setattr(scanner, "_fetch_via_tarball", lambda *a, **k: None)


def test_github_error_on_committed_env_is_not_a_pass(monkeypatch):
    _github(monkeypatch, failing={".env"})
    result = scanner.scan_repo("acme/demo")
    assert result["status"] == "INCONCLUSIVE"
    assert result["coverage"]["fetch_failed"] == 1
    assert "3 of 4" in result["inconclusive_reason"]
    assert _gates(result)["g1"]["state"] == "warning"


def test_same_repository_reports_the_env_file_once_github_recovers(monkeypatch):
    _github(monkeypatch)
    result = scanner.scan_repo("acme/demo")
    assert any(f["ruleId"] == "ENV_COMMITTED" for f in result["findings"])
    assert result["status"] in {"NEEDS_REVIEW", "SHIP_BLOCKED"}


def _result(**coverage):
    return {"ok": True, "status": "INCONCLUSIVE", "score": 100, "findings": [], "gates": [],
            "inconclusive_reason": "partial", "coverage": {**FULL, **coverage}}


def test_failed_downloads_are_not_cached_against_the_commit(monkeypatch, tmp_path):
    monkeypatch.setattr(persistent_scan_cache, "CACHE_DB_PATH", str(tmp_path / "scan.sqlite3"))
    for suffix, coverage, cached in (("retry", {"fetch_failed": 2, "truncated": True}, False),
                                     ("capped", {"truncated": True}, True)):
        key, sha = f"github:acme/{suffix}-fail-closed", "f" * 40
        persistent_scan_cache.put(key, sha, _result(**coverage))
        assert (persistent_scan_cache.get(key, sha) is not None) is cached
        app._cache_put(key, sha, _result(**coverage))
        assert (app._cache_get(key, sha) is not None) is cached


def test_commercial_scan_reports_coverage_and_rescans_after_failed_downloads(monkeypatch, tmp_path):
    monkeypatch.setattr(commercial, "CACHE_DB_PATH", str(tmp_path / "commercial.sqlite3"))
    monkeypatch.setattr(commercial, "resolve_repo_identity", lambda _: {
        "ok": True, "owner": "acme", "repo": "demo", "full_name": "acme/demo",
        "default_branch": "main", "commit_sha": "abc"})
    results = [_result(fetch_failed=1, truncated=True), {**_result(), "status": "SAFE_TO_SHIP"}]
    monkeypatch.setattr(commercial, "scan_repo", lambda _: results.pop(0))
    first, _ = commercial.commercial_scan("acme/demo")
    assert first["status"] == "INCONCLUSIVE"
    assert first["coverage"]["fetch_failed"] == 1 and first["inconclusive_reason"] == "partial"
    second, _ = commercial.commercial_scan("acme/demo")
    assert second["status"] == "SAFE_TO_SHIP" and second["cache_hit"] is False
