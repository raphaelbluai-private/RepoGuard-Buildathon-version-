"""Dec 18 GitLab/Bitbucket clone-path fix: provider archive rung +
low-speed negotiation window.

Hosted re-probe evidence: GitLab 0/3 and Bitbucket-large timed out at
~65 s because smart-HTTP negotiation pauses exceeded the git low-speed
abort (1 KB/s × 20 s). The archive rung downloads the provider tar.gz
over plain HTTPS (no pack negotiation); the clone low-speed window is
60 s so negotiation pauses survive while blackholes still abort.
"""

import io
import tarfile

import pytest

import source_resolution as sr
from source_adapters import _git_env


def _tar_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name=f"repo-HEAD/{path}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def test_low_speed_window_survives_negotiation_pauses():
    env = _git_env("gitlab", "https://gitlab.com/acme/widget.git")
    pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
             for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert pairs["http.lowSpeedLimit"] == "1000"
    assert pairs["http.lowSpeedTime"] == "60"


def test_gitlab_archive_url():
    url, repo_id, repo_url = sr._provider_archive_url(
        "gitlab", "https://gitlab.com/gitlab-org/gitlab-shell", None)
    assert url == ("https://gitlab.com/api/v4/projects/"
                   "gitlab-org%2Fgitlab-shell/repository/archive.tar.gz?sha=HEAD")
    assert repo_id == "gitlab-org/gitlab-shell"


def test_bitbucket_archive_url():
    url, repo_id, _ = sr._provider_archive_url(
        "bitbucket", "https://bitbucket.org/atlassian/aui", None)
    assert url == "https://bitbucket.org/atlassian/aui/get/HEAD.tar.gz"
    assert repo_id == "atlassian/aui"


def test_archive_snapshot_parses_and_names_provider(monkeypatch):
    raw = _tar_bytes({"README.md": "# hi\n", "src/app.py": "print('x')\n"})
    monkeypatch.setattr(sr, "_download_archive", lambda url, headers: raw)
    snap = sr.fetch_provider_archive("gitlab", "https://gitlab.com/gitlab-org/gitlab-shell")
    assert snap["ok"] is True
    assert snap["provider"] == "gitlab"
    assert snap["coverage"]["files_examined"] == 2
    assert snap["metadata"]["adapter_version"] == "gitlab-archive-1.0.0"


def test_archive_rung_runs_before_clone_and_scans(monkeypatch):
    raw = _tar_bytes({"main.py": "import os\nos.system('id')\n"})
    monkeypatch.setattr(sr, "_download_archive", lambda url, headers: raw)

    def _no_clone(*args, **kwargs):
        raise AssertionError("clone rung must not run when archive succeeds")

    monkeypatch.setattr(sr, "fetch_snapshot", _no_clone)
    result = sr.resolve_and_scan(repo="https://bitbucket.org/atlassian/aui")
    assert result["resolution"]["rung"] == "provider_archive"
    assert result["resolution"]["attempts"][0]["rung"] == "provider_archive"
    assert result["resolution"]["attempts"][0]["outcome"] == "ok"


def test_archive_failure_falls_through_to_clone(monkeypatch):
    def _boom(url, headers):
        raise RuntimeError("Archive download returned HTTP 404")

    monkeypatch.setattr(sr, "_download_archive", _boom)
    monkeypatch.setattr(sr, "fetch_snapshot", lambda *a, **k: {
        "ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
        "message": "clone failed"})
    result = sr.resolve_and_scan(repo="https://gitlab.com/gitlab-org/gitlab-shell")
    rungs = [a["rung"] for a in result["resolution"]["attempts"]]
    assert rungs[0] == "provider_archive"
    assert "provider_clone_public" in rungs
    assert result["ok"] is False  # honest access-required, never a verdict


def test_download_rejects_non_https_and_private_destinations(monkeypatch):
    with pytest.raises(ValueError):
        sr._download_archive("http://gitlab.com/x.tar.gz", {})
    monkeypatch.setattr(sr, "_validate_destination_ips",
                        lambda host: (_ for _ in ()).throw(
                            ValueError("Repository destination resolves to a private or reserved network")))
    with pytest.raises(ValueError):
        sr._download_archive("https://gitlab.com/x.tar.gz", {})
