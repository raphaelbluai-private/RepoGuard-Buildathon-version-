"""x402 fix package regression tests (Dec 18, 2026 conformance F1–F5).

Battery source: repoguard-conformance.md — canonical rail shapes
{files}/{archive_b64}/{source_url} settled then returned 0/0
INCONCLUSIVE SCAN_FAILED (repo:null rejected by pydantic, 422
laundered by the rail); Burst B paid-undelivered 10/20 (gate
acquired before cache lookup); express/lodash enumeration timeout
(objectsize ls-tree over promisor clones + GitHub 60/hr quota);
GitLab 0/5 + Bitbucket 0/4 hosted clone failures; price $0.07 vs
v2 $0.50.

Rail contract matched here:
- GET /internal/repoguard/capacity -> 200 {accept:true, cache_hit?}
  / 503 {accept:false, retry_after_s, cache_hit?}; params repo,
  source_url, provider, has_files, has_archive, credentialed;
  parameterless answers from gate state.
- ONLY 422 REPOSITORY_ACCESS_REQUIRED delivers as paid INCONCLUSIVE;
  every other failure is 5xx. ok:true never carries examined=0.
"""
import base64
import io
import json
import subprocess
import tarfile
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

import commerce_app_v2 as appmod
import persistent_scan_cache
import scanner
import source_adapters as sa
import source_resolution

SECRET = "test-rail-internal-secret"
HEADERS = {"x-rail-internal-secret": SECRET}
SECRET_JS = 'const apiKey = "sk-' + "A" * 24 + '";\n'

# Exact dict the rail forwards (repoguard-engine.mjs scanWithRealEngine):
# every unset field is null, including repo.
RAIL_FILES_SHAPE = {
    "repo": None, "provider": None, "source_url": None,
    "archive_b64": None,
    "files": [
        {"path": "src/config.js", "content": SECRET_JS},
        {"path": "src/server.js", "content": "const express = require('express');\n"},
    ],
    "credentials": None, "ref": None,
}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("RAIL_INTERNAL_SECRET", SECRET)
    return TestClient(appmod.app)


def _zip_b64(files: dict[str, str]) -> str:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path, content in files.items():
            zf.writestr(path, content)
    return base64.b64encode(buf.getvalue()).decode()


def _fake_snapshot(provider="github", repo_id="octocat/Hello-World"):
    file_map = {
        "README.md": "# Hello\n\nInstall: make install\nRun: make run\n",
        "src/config.js": SECRET_JS,
    }
    return {
        "ok": True, "provider": provider, "repository_id": repo_id,
        "repository_url": f"https://github.com/{repo_id}",
        "default_branch": "main", "commit_sha": "abc123",
        "commit_timestamp": "2026-12-18T00:00:00Z", "visibility": "public",
        "credentialed": False,
        "files": [{"path": p, "size": len(c), "content_hash": "sha256:x", "content": c}
                  for p, c in file_map.items()],
        "file_map": file_map,
        "coverage": {"files_examined": len(file_map), "files_total": len(file_map),
                     "truncated": False, "skipped_binary": 0,
                     "skipped_oversize": 0, "fetch_failed": 0},
        "metadata": {"adapter_version": "github-git-1.1.0"},
    }


@pytest.fixture()
def hermetic_identity(monkeypatch):
    monkeypatch.setattr(
        appmod, "repo_head_identity",
        lambda provider, target, credentials=None, timeout=90: (
            f"{provider}:octocat/Hello-World", None, "https://github.com/octocat/Hello-World"))


# ─── F1: hosted-shape regression (all shapes examine > 0 files) ─────────────

def test_repo_request_accepts_null_and_omitted_repo():
    assert appmod.RepoRequest(repo=None).repo == ""
    assert appmod.RepoRequest().repo == ""
    assert appmod.RepoRequest(repo="").repo == ""


def test_internal_files_shape_with_null_repo_examines(client):
    r = client.post("/internal/repoguard/scan", json=RAIL_FILES_SHAPE, headers=HEADERS)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["ok"] is True
    assert result["coverage"]["files_examined"] > 0
    assert result["status"] == "SHIP_BLOCKED"  # sk- secret in src/config.js


def test_internal_archive_shape_with_null_repo_examines(client):
    body = dict(RAIL_FILES_SHAPE, files=None, archive_b64=_zip_b64({
        "src/config.js": SECRET_JS,
        "README.md": "# X\n\nInstall: x\nRun: y\n",
    }))
    r = client.post("/internal/repoguard/scan", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["coverage"]["files_examined"] > 0
    assert result["status"] == "SHIP_BLOCKED"
    assert result["resolution"]["rung"] == "archive_upload"


def test_internal_source_url_shape_with_null_repo_examines(client, monkeypatch, hermetic_identity):
    monkeypatch.setattr(source_resolution, "fetch_snapshot",
                        lambda *a, **kw: _fake_snapshot())
    body = dict(RAIL_FILES_SHAPE, files=None,
                source_url="https://github.com/octocat/Hello-World")
    r = client.post("/internal/repoguard/scan", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["coverage"]["files_examined"] > 0
    assert result["status"] == "SHIP_BLOCKED"


def test_internal_repo_shape_examines(client, monkeypatch, hermetic_identity):
    monkeypatch.setattr(source_resolution, "fetch_snapshot",
                        lambda *a, **kw: _fake_snapshot())
    body = dict(RAIL_FILES_SHAPE, files=None, repo="octocat/Hello-World")
    r = client.post("/internal/repoguard/scan", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["coverage"]["files_examined"] > 0


def test_internal_clean_files_shape_safe_with_coverage(client):
    body = dict(RAIL_FILES_SHAPE, files=[
        {"path": "README.md", "content": "# X\n\nInstall: x\nRun: y\n"},
        {"path": "src/a.js", "content": "const x = 1;\n"},
    ])
    r = client.post("/internal/repoguard/scan", json=body, headers=HEADERS)
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["status"] == "SAFE_TO_SHIP"
    assert result["coverage"]["files_examined"] == 2


# ─── F1: error taxonomy ──────────────────────────────────────────────────────

def test_internal_contract_error_is_502_not_inconclusive(client, monkeypatch):
    monkeypatch.setattr(appmod, "resolve_and_scan", lambda **kw: {
        "ok": False, "error": "INVALID_ARCHIVE", "message": "bad archive"})
    r = client.post("/internal/repoguard/scan",
                    json={"archive_b64": "AAAA"}, headers=HEADERS)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "CONTRACT_ERROR"
    assert detail["cause"] == "INVALID_ARCHIVE"


def test_internal_access_outcome_normalized_with_unlock(client, monkeypatch):
    monkeypatch.setattr(appmod, "resolve_and_scan", lambda **kw: {
        "ok": False, "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
        "message": "not reachable"})
    r = client.post("/internal/repoguard/scan",
                    json={"repo": "private/thing"}, headers=HEADERS)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "REPOSITORY_ACCESS_REQUIRED"
    assert detail["cause"] == "REPO_NOT_PUBLIC_OR_INACCESSIBLE"
    assert detail["unlock"]  # synthesized unlock guidance


def test_internal_retryable_error_is_503(client, monkeypatch):
    monkeypatch.setattr(appmod, "resolve_and_scan", lambda **kw: {
        "ok": False, "error": "RATE_LIMIT", "message": "quota"})
    r = client.post("/internal/repoguard/scan",
                    json={"repo": "octocat/Hello-World"}, headers=HEADERS)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "RATE_LIMIT"


def test_internal_ok_true_with_zero_examined_never_delivers(client, monkeypatch):
    monkeypatch.setattr(appmod, "resolve_and_scan", lambda **kw: {
        "ok": True, "status": "INCONCLUSIVE", "score": 97, "findings": [],
        "coverage": {"files_examined": 0, "files_total": 0, "truncated": False},
        "filesScanned": [], "gates": []})
    r = client.post("/internal/repoguard/scan", json=RAIL_FILES_SHAPE, headers=HEADERS)
    assert r.status_code == 502, r.text  # contract class, never a 200 verdict
    assert r.json()["detail"]["cause"] == "NO_EXAMINABLE_FILES"


def test_internal_validation_error_is_502(client):
    r = client.post("/internal/repoguard/scan",
                    json={"repo": 123, "files": "not-a-list"}, headers=HEADERS)
    assert r.status_code == 502, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "CONTRACT_ERROR"
    assert detail["cause"] == "VALIDATION_ERROR"
    assert "not-a-list" not in r.text  # input never echoed


def test_empty_repo_snapshot_is_no_examinable_files():
    from provider_scanner import scan_snapshot
    snap = _fake_snapshot()
    snap["file_map"] = {}
    snap["files"] = []
    snap["coverage"] = {"files_examined": 0, "files_total": 0, "truncated": False,
                        "skipped_binary": 0, "skipped_oversize": 0, "fetch_failed": 0}
    result = scan_snapshot(snap)
    assert result["ok"] is False
    assert result["error"] == "NO_EXAMINABLE_FILES"


# ─── F2: capacity endpoint + gate/cache ordering ────────────────────────────

def test_capacity_requires_secret(client):
    assert client.get("/internal/repoguard/capacity").status_code == 404
    assert client.get("/internal/repoguard/capacity",
                      headers={"x-rail-internal-secret": "wrong"}).status_code == 404


def test_capacity_parameterless_answers_from_gate_state(client):
    r = client.get("/internal/repoguard/capacity", headers=HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accept"] is True
    assert body["cache_hit"] is False
    assert body["gate"]["available"] >= 1


@pytest.fixture()
def saturated_gate():
    gate = appmod.SCAN_CONCURRENCY_GATE
    acquired = 0
    while gate.try_acquire():
        acquired += 1
    yield gate
    for _ in range(acquired):
        gate.release()


def test_capacity_saturated_refuses_with_retry_after(client, saturated_gate):
    r = client.get("/internal/repoguard/capacity", headers=HEADERS)
    assert r.status_code == 503, r.text
    body = r.json()
    assert body["accept"] is False
    assert body["cache_hit"] is False
    assert isinstance(body["retry_after_s"], int) and body["retry_after_s"] >= 1
    assert r.headers.get("retry-after") == str(body["retry_after_s"])


def test_capacity_files_shape_has_no_cache_fast_lane(client, saturated_gate):
    r = client.get("/internal/repoguard/capacity",
                   params={"has_files": "true"}, headers=HEADERS)
    assert r.status_code == 503
    assert r.json()["cache_hit"] is False


@pytest.fixture()
def seeded_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(persistent_scan_cache, "CACHE_DB_PATH",
                        str(tmp_path / "cache.sqlite3"))
    monkeypatch.setattr(
        appmod, "repo_head_identity",
        lambda provider, target, credentials=None, timeout=90: (
            "github:octocat/Hello-World", "abc123",
            "https://github.com/octocat/Hello-World"))
    cached_result = {
        "ok": True, "provider": "github",
        "repo": {"fullName": "octocat/Hello-World",
                 "url": "https://github.com/octocat/Hello-World"},
        "commitSha": "abc123", "status": "SAFE_TO_SHIP", "score": 100,
        "findings": [], "gates": [], "filesScanned": ["README.md"],
        "coverage": {"files_examined": 1, "files_total": 1, "truncated": False},
    }
    persistent_scan_cache.put("github:octocat/Hello-World", "abc123", cached_result)
    return cached_result


def test_capacity_cache_probe_fast_lanes_when_saturated(client, saturated_gate, seeded_cache):
    r = client.get("/internal/repoguard/capacity",
                   params={"repo": "octocat/Hello-World"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accept"] is True
    assert body["cache_hit"] is True


def test_cache_hit_scan_bypasses_saturated_gate(client, saturated_gate, seeded_cache):
    r = client.post("/internal/repoguard/scan",
                    json={"repo": "octocat/Hello-World"}, headers=HEADERS)
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["cache"]["hit"] is True
    assert payload["result"]["status"] == "SAFE_TO_SHIP"


def test_uncached_scan_refused_when_gate_saturated(client, saturated_gate):
    r = client.post("/internal/repoguard/scan", json=RAIL_FILES_SHAPE, headers=HEADERS)
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["error"] == "SCAN_CAPACITY_EXHAUSTED"


def test_gate_introspection_and_retry_estimate():
    from launch_security import ScanConcurrencyGate
    gate = ScanConcurrencyGate(limit=2)
    assert gate.available() == 2 and gate.in_use() == 0
    assert gate.retry_after_s() == 5  # no history yet
    assert gate.try_acquire() and gate.try_acquire()
    assert gate.available() == 0 and gate.in_use() == 2
    assert gate.try_acquire() is False
    gate.release(); gate.release()
    assert gate.available() == 2
    assert 2 <= gate.retry_after_s() <= 60


# ─── F4: enumeration (names-first + batched fetch) ───────────────────────────

def _make_local_repo(tmp_path, n_files=120):
    src = tmp_path / "src"
    src.mkdir()
    (src / "src").mkdir()
    (src / "package.json").write_text(json.dumps(
        {"name": "x", "scripts": {"build": "make", "start": "node ."}}))
    (src / "README.md").write_text("# X\n\nInstall: x\nRun: y\n")
    (src / "src" / "config.js").write_text(SECRET_JS)
    (src / "src" / "blob.bin.js").write_bytes(b"\x00\x01\x02binary")
    (src / "src" / "big.js").write_text("x" * (600 * 1024))
    for i in range(n_files):
        (src / "src" / f"mod{i}.js").write_text(f"const x{i} = {i};\n")
    env = ["git", "-C", str(src)]
    subprocess.run([*env, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*env, "add", "-A"], check=True)
    subprocess.run([*env, "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", "x"], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-checkout", str(src), str(clone)],
                   check=True)
    return str(clone)


def test_enumeration_names_first_batched(tmp_path, monkeypatch):
    repo_dir = _make_local_repo(tmp_path)
    calls: list[list[str]] = []
    orig = sa._run_git

    def counting(args, *a, **kw):
        calls.append(list(args))
        return orig(args, *a, **kw)

    monkeypatch.setattr(sa, "_run_git", counting)
    started = time.monotonic()
    file_map, _meta, coverage = sa._collect_tree_files(repo_dir, "github", scanner.CORE_FILES)
    elapsed = time.monotonic() - started

    assert elapsed < 10, f"enumeration took {elapsed:.1f}s"
    # The defect was per-blob objectsize inside ls-tree; sizes now
    # come from one batched cat-file --batch-check.
    assert not any("ls-tree" in c and "objectsize" in " ".join(c) for c in calls)
    batch_checks = [c for c in calls if "cat-file" in c and any("batch-check" in x for x in c)]
    batches = [c for c in calls if "cat-file" in c and "--batch" in c]
    assert len(batch_checks) == 1 and len(batches) == 1
    assert len(calls) <= 5  # ls-tree + batch-check + batch (+/- fallback)
    assert "src/config.js" in file_map
    assert coverage["files_examined"] >= 120
    assert coverage["skipped_binary"] >= 1     # NUL-content file
    assert coverage["skipped_oversize"] >= 1   # 600KB file
    assert coverage["truncated"] is True       # oversize reported, not hidden


# ─── F4: GitHub API rung tarball batching ────────────────────────────────────

class _FakeResponse:
    def __init__(self, status_code=200, payload=None, headers=None, raw=b""):
        self.status_code = status_code
        self._payload = payload
        self.headers = headers or {}
        self._raw = raw
        self.text = ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_content(self, chunk_size=65536):
        for i in range(0, len(self._raw), chunk_size):
            yield self._raw[i:i + chunk_size]


def _tarball_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for path, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(f"owner-repo-abc123/{path}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _github_fake(monkeypatch, tarball_status=200, meta_headers=None):
    files = {f"src/mod{i}.js": f"const x{i} = {i};\n" for i in range(50)}
    files["src/config.js"] = SECRET_JS
    files["README.md"] = "# X\n\nInstall: x\nRun: y\n"
    raw = _tarball_bytes(files)
    calls: list[str] = []

    def fake_get(url, headers=None, timeout=None, stream=False):
        calls.append(url)
        if url.endswith("/tarball/main"):
            return _FakeResponse(tarball_status, raw=raw)
        if "/branches/" in url:
            return _FakeResponse(200, {"commit": {"sha": "abc123", "commit": {
                "committer": {"date": "2026-12-18T00:00:00Z"}}}})
        if "/git/trees/" in url:
            return _FakeResponse(200, {"tree": [
                {"path": p, "type": "blob", "size": len(c)} for p, c in files.items()],
                "truncated": False})
        if "/contents/" in url:
            path = url.split("/contents/", 1)[1].split("?", 1)[0]
            return _FakeResponse(200, {"encoding": "base64", "content":
                base64.b64encode(files[path].encode()).decode()})
        return _FakeResponse(200, {"default_branch": "main", "private": False,
                                   "stargazers_count": 1, "language": "JavaScript",
                                   "description": "x"},
                             headers=meta_headers or {})

    monkeypatch.setattr(scanner.requests, "get", fake_get)
    return calls


def test_github_api_rung_tarball_batches_whole_tree(monkeypatch):
    calls = _github_fake(monkeypatch)
    result = scanner.scan_repo("owner/repo")
    assert result["ok"] is True, result
    assert result["coverage"]["files_examined"] == 52
    assert result["status"] == "SHIP_BLOCKED"
    # meta + head + tarball = 3 API requests for a 52-file repo
    # (Contents-API path would cost 55 and die on the 60/hr quota).
    assert len(calls) == 3, calls


def test_github_api_rung_falls_back_when_tarball_unavailable(monkeypatch):
    _github_fake(monkeypatch, tarball_status=500)
    result = scanner.scan_repo("owner/repo")
    assert result["ok"] is True, result
    assert result["coverage"]["files_examined"] == 52
    assert result["status"] == "SHIP_BLOCKED"


def test_github_api_rung_honest_on_exhausted_quota(monkeypatch):
    _github_fake(monkeypatch, meta_headers={"X-RateLimit-Remaining": "0"})
    result = scanner.scan_repo("owner/repo")
    assert result["ok"] is False
    assert result["error"] == "RATE_LIMIT"


# ─── F3: GitLab/Bitbucket clone path ─────────────────────────────────────────

def test_clone_url_normalizes_git_suffix_for_gitlab_bitbucket():
    ref = sa.build_clone_url("gitlab", "https://gitlab.com/pages/plain-html")
    assert ref.clone_url == "https://gitlab.com/pages/plain-html.git"
    assert ref.repository_url == "https://gitlab.com/pages/plain-html"
    ref = sa.build_clone_url("bitbucket", "https://bitbucket.org/snakeyaml/snakeyaml")
    assert ref.clone_url == "https://bitbucket.org/snakeyaml/snakeyaml.git"
    # Already-suffixed and suffix-less-canonical hosts unchanged.
    assert sa.build_clone_url(
        "gitlab", "https://gitlab.com/a/b.git").clone_url == "https://gitlab.com/a/b.git"
    assert sa.build_clone_url(
        "sourcehut", "https://git.sr.ht/~user/repo").clone_url == "https://git.sr.ht/~user/repo"


@pytest.mark.parametrize("stderr,expected", [
    ("fatal: unable to access 'https://gitlab.com/a/b/': The requested URL returned error: 301", "REDIRECT"),
    ("warning: filtering not recognized by server, ignoring", "FILTER_UNSUPPORTED"),
    ("fatal: Authentication failed for 'https://gitlab.com/a/b.git/'", "AUTH"),
    ("remote: The project you were looking for could not be found.\nfatal: repository 'x' not found", "NOT_FOUND"),
    ("fatal: unable to access: Could not resolve host: gitlab.com", "NETWORK"),
    ("fatal: unable to access: SSL certificate problem", "TLS"),
    ("fatal: something entirely different", "UNKNOWN"),
])
def test_classify_clone_failure(stderr, expected):
    assert sa.classify_clone_failure(stderr) == expected


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _stub_git_for_clone(monkeypatch, clone_results):
    """clone_results: list of _Proc returned for successive clone calls."""
    clone_calls: list[list[str]] = []
    contents = {"README.md": b"# X\n\nInstall: x\nRun: y\n", "a.js": b"const a = 1;\n"}
    oids = {p: f"{i:040d}" for i, p in enumerate(contents)}

    def fake_run_git(args, provider, timeout=20, cwd=None, text=True,
                     clone_url=None, credentials=None, input_data=None):
        joined = " ".join(args)
        if "clone" in args:
            clone_calls.append(list(args))
            return clone_results[min(len(clone_calls) - 1, len(clone_results) - 1)]
        if "rev-parse" in args:
            return _Proc(0, "abc123\n")
        if "branch" in args:
            return _Proc(0, "main\n")
        if "show" in args and "-s" in args:
            return _Proc(0, "2026-12-18T00:00:00Z\n")
        if "ls-tree" in args:
            out = b"".join(
                f"100644 blob {oids[p]}\t{p}".encode() + b"\x00" for p in contents)
            return _Proc(0, out)
        if "cat-file" in args and any("batch-check" in a for a in args):
            out = "\n".join(f"{oids[p]} blob {len(c)}" for p, c in contents.items())
            return _Proc(0, out.encode())
        if "cat-file" in args:
            out = b""
            for p, c in contents.items():
                out += f"{oids[p]} blob {len(c)}\n".encode() + c + b"\n"
            return _Proc(0, out)
        return _Proc(0, "")

    monkeypatch.setattr(sa, "_run_git", fake_run_git)
    return clone_calls


def test_clone_retries_without_filter_on_filter_rejection(monkeypatch):
    clone_calls = _stub_git_for_clone(monkeypatch, [
        _Proc(128, "", "fatal: filtering not recognized by server"),
        _Proc(0, ""),
    ])
    snap = sa.fetch_snapshot("github", "owner/repo", scanner.CORE_FILES)
    assert snap["ok"] is True, snap
    assert len(clone_calls) == 2
    assert "--filter=blob:none" in clone_calls[0]
    assert "--filter=blob:none" not in clone_calls[1]
    # --depth must keep its value adjacent (arg-order regression).
    for call in clone_calls:
        assert call[call.index("--depth") + 1] == "1"
    assert snap["coverage"]["files_examined"] == 2


def test_clone_auth_failure_classified_and_not_retried(monkeypatch):
    clone_calls = _stub_git_for_clone(monkeypatch, [
        _Proc(128, "", "fatal: Authentication failed for 'https://github.com/o/r.git/'"),
    ])
    snap = sa.fetch_snapshot("github", "owner/repo", scanner.CORE_FILES)
    assert snap["ok"] is False
    assert snap["clone_failure_class"] == "AUTH"
    assert "AUTH" in snap["message"]
    assert len(clone_calls) == 1


# ─── F5: price ───────────────────────────────────────────────────────────────

def test_direct_scan_price_is_v2():
    from product_catalog import get_product
    assert get_product("repo_scan").price_usd == "0.50"
