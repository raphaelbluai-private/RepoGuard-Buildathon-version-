"""Source-resolution ladder tests (Stage 1 + audit fixes #2/#5)."""
import base64
import io
import json
import zipfile

import pytest

import scanner
import source_adapters
import source_resolution
from source_resolution import (
    redact,
    resolve_and_scan,
    snapshot_from_archive,
)


def _zip_b64(files: dict[str, str]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path, content in files.items():
            zf.writestr(path, content)
    return base64.b64encode(buf.getvalue()).decode()


CLEAN_REPO = {
    "README.md": "# Demo\n\n## Install\npip install x\n\n## Run\npython app.py\n",
    "src/app.py": "print('hello')\n",
}


def test_archive_rung_scans_uploaded_repo():
    result = resolve_and_scan(archive_b64=_zip_b64(CLEAN_REPO), repo="acme/demo")
    assert result["ok"] is True
    assert result["resolution"]["rung"] == "archive_upload"
    assert result["status"] == "SAFE_TO_SHIP"
    assert result["coverage"]["files_examined"] == 2


def test_archive_rung_blocks_secrets_anywhere_in_tree():
    files = dict(CLEAN_REPO)
    files["src/config.js"] = "const k = 'sk-" + "A" * 24 + "';\n"
    result = resolve_and_scan(archive_b64=_zip_b64(files))
    assert result["status"] == "SHIP_BLOCKED"


def test_archive_path_traversal_rejected():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.txt", "x")
    snapshot = snapshot_from_archive(base64.b64encode(buf.getvalue()).decode())
    assert snapshot["ok"] is False
    assert snapshot["error"] == "UNSAFE_ARCHIVE"


def test_archive_invalid_base64_rejected():
    snapshot = snapshot_from_archive("!!!not-base64!!!")
    assert snapshot["ok"] is False


def test_inline_files_rung():
    result = resolve_and_scan(files=[{"path": "a.py", "content": "x = 1\n"}])
    assert result["ok"] is True
    assert result["resolution"]["rung"] == "inline_files"


def test_host_mismatch_rejected_explicitly():
    result = resolve_and_scan(
        repo="https://gitlab.com/acme/widget", provider="github")
    assert result["ok"] is False
    assert result["error"] == "HOST_MISMATCH"


def test_wrong_host_never_scans_github(monkeypatch):
    # A GitLab URL must never be resolved against api.github.com.
    def _boom(*args, **kwargs):
        raise AssertionError("GitHub API rung must not run for a GitLab URL")

    monkeypatch.setattr(source_resolution, "scan_repo", _boom)
    monkeypatch.setattr(
        source_resolution, "fetch_snapshot",
        lambda *a, **k: {"ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
                         "message": "not reachable"})
    result = resolve_and_scan(repo="https://gitlab.com/acme/widget")
    assert result["ok"] is False
    assert result["error"] == "REPOSITORY_ACCESS_REQUIRED"
    assert result["unlock"]


def test_unreachable_repo_returns_unlock_guidance(monkeypatch):
    monkeypatch.setattr(
        source_resolution, "fetch_snapshot",
        lambda *a, **k: {"ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
                         "message": "not reachable"})
    monkeypatch.setattr(
        source_resolution, "scan_repo",
        lambda *a, **k: {"ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
                         "message": "not reachable"})
    result = resolve_and_scan(repo="acme/private-thing")
    assert result["error"] == "REPOSITORY_ACCESS_REQUIRED"
    joined = " ".join(result["unlock"]).lower()
    assert "token" in joined and "archive" in joined
    assert result["resolution"]["attempts"]


def test_credentials_never_echoed(monkeypatch):
    secret = "ghp_" + "Z" * 36

    def fake_fetch(provider, target, core, credentials=None, git_ref=None):
        return {"ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
                "message": f"auth failed for {secret}"}

    monkeypatch.setattr(source_resolution, "fetch_snapshot", fake_fetch)
    monkeypatch.setattr(
        source_resolution, "scan_repo",
        lambda *a, **k: {"ok": False, "error": "X", "message": f"bad {secret}"})
    result = resolve_and_scan(
        repo="acme/private-thing",
        credentials={"kind": "token", "token": secret})
    serialized = json.dumps(result)
    assert secret not in serialized
    assert redact(f"leak {secret}", {"token": secret}) == "leak [REDACTED]"


def test_credentialed_rung_runs_before_public(monkeypatch):
    seen = []

    def fake_fetch(provider, target, core, credentials=None, git_ref=None):
        seen.append(bool(credentials))
        if credentials:
            return {
                "ok": True, "provider": provider, "repository_id": "acme/private-thing",
                "repository_url": "https://github.com/acme/private-thing",
                "default_branch": "main", "commit_sha": "abc", "commit_timestamp": None,
                "visibility": "authenticated", "credentialed": True,
                "files": [], "file_map": {"README.md": "# x\ninstall run\n"},
                "coverage": {"files_examined": 1, "files_total": 1, "truncated": False},
                "metadata": {"adapter_version": "test"},
            }
        return {"ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE", "message": "no"}

    monkeypatch.setattr(source_resolution, "fetch_snapshot", fake_fetch)
    fake_token = "tok-" + "1234" + "56789"  # assembled: not a credential literal
    result = resolve_and_scan(
        repo="acme/private-thing",
        credentials={"kind": "token", "token": fake_token})
    assert result["ok"] is True
    assert result["resolution"]["rung"] == "provider_clone_credentialed"
    assert seen == [True]


def test_ssrf_metadata_and_private_hosts_rejected():
    for url in (
        "https://169.254.169.254/latest/meta-data",
        "https://127.0.0.1/acme/repo.git",
        "https://10.0.0.5/acme/repo.git",
        "https://[::1]/acme/repo.git",
    ):
        result = resolve_and_scan(source_url=url)
        assert result["ok"] is False
        assert result["error"] in {"UNSAFE_REPOSITORY_DESTINATION", "REPOSITORY_ACCESS_REQUIRED"}


def test_generic_git_dns_rebinding_rejected(monkeypatch):
    monkeypatch.setattr(
        source_adapters, "_resolve_host_ips", lambda host: {"169.254.169.254"})
    with pytest.raises(ValueError, match="private or reserved"):
        source_adapters.build_clone_url(
            "generic_git", "https://git.example.com/acme/repo.git")


def test_generic_git_public_host_accepted(monkeypatch):
    monkeypatch.setattr(
        source_adapters, "_resolve_host_ips", lambda host: {"93.184.216.34"})
    ref = source_adapters.build_clone_url(
        "generic_git", "https://git.acme.example/acme/repo.git")
    assert ref.provider == "generic_git"


def test_normalize_repo_host_aware():
    for bad in (
        "https://gitlab.com/gitlab-org/gitlab",
        "https://bitbucket.org/atlassian/python-bitbucket",
        "example.com/repo.zip",
        "/tmp/some/local/path",
    ):
        owner, repo, err = scanner.normalize_repo(bad)
        assert err and err.startswith("HOST_MISMATCH"), bad
    owner, repo, err = scanner.normalize_repo("https://github.com/octocat/Hello-World")
    assert (owner, repo, err) == ("octocat", "Hello-World", None)
    owner, repo, err = scanner.normalize_repo("octocat/Hello-World")
    assert (owner, repo, err) == ("octocat", "Hello-World", None)


def test_provider_detection():
    assert source_adapters.detect_provider_from_url("https://github.com/a/b") == "github"
    assert source_adapters.detect_provider_from_url("https://gitlab.com/a/b") == "gitlab"
    assert source_adapters.detect_provider_from_url("https://bitbucket.org/a/b") == "bitbucket"
    assert source_adapters.detect_provider_from_url("https://git.acme.example/a/b") is None
