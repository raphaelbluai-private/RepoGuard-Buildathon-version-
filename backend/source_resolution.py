"""Source-resolution ladder: never turn down a transaction for lack of a rung.

Melvin's direction (Dec 17, 2026): RepoGuard must be able to assess any
repository the buying agent controls or has access to. Resolution tries, in
order:

  1. archive upload (zip / tar.gz / tar) — the universal fallback the buyer
     can always produce from a repo it controls;
  2. provider clone with buyer-supplied per-request credentials
     (GitHub PAT / GitHub App installation token / GitLab token /
     Bitbucket app password);
  3. provider public clone (host auto-detected from the URL);
  4. generic HTTPS git clone (self-hosted GitLab/Gitea/Forgejo/any public
     git host) behind the SSRF boundary;
  5. GitHub Contents/Trees API (public or token-authenticated).

If every rung fails, the response is REPOSITORY_ACCESS_REQUIRED with the
exact access that would unlock the scan — a decline is only ever "you have
not granted access yet", never "we cannot point at that repository".

Credential rules (hard): per-request only, in-memory only, passed to git via
host-scoped config, never persisted, never logged, redacted from errors,
results, provenance, and cache keys. Credentialed scans are never cached.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import tarfile
import zipfile
from typing import Any
from urllib.parse import urlparse

from scanner import CORE_FILES, scan_repo
from source_adapters import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    MAX_TREE_FILES,
    build_clone_url,
    detect_provider_from_url,
    fetch_snapshot,
    normalize_provider_key,
    _auth_header,
    _is_binary_path,
    _validate_destination_ips,
)
from provider_scanner import scan_snapshot

MAX_ARCHIVE_BYTES = 12_000_000          # decoded archive cap
MAX_ARCHIVE_MEMBERS = 4000

_SECRETISH_RE = re.compile(
    r"(?i)(ghp_[A-Za-z0-9]{8,}|github_pat_[A-Za-z0-9_]{8,}|glpat-[A-Za-z0-9_-]{8,}|"
    r"xoxb-[A-Za-z0-9-]{8,}|sk-[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{16}|"
    r"Authorization:\s*(?:Basic|Bearer)\s+\S+|-----BEGIN [^-]*PRIVATE KEY-----)"
)


def redact(text: Any, credentials: dict | None = None) -> str:
    """Scrub credential material from any string leaving this module."""
    out = str(text or "")
    if credentials:
        for value in (credentials.get("token"), credentials.get("username")):
            if value and len(str(value)) >= 4:
                out = out.replace(str(value), "[REDACTED]")
        token = str(credentials.get("token") or "")
        if token:
            basic = base64.b64encode(
                f"{credentials.get('username') or ''}:{token}".encode()).decode()
            out = out.replace(basic, "[REDACTED]")
            for user in ("x-access-token", "oauth2", "x-token-auth"):
                out = out.replace(
                    base64.b64encode(f"{user}:{token}".encode()).decode(), "[REDACTED]")
    return _SECRETISH_RE.sub("[REDACTED]", out)


def _unlock_guidance(provider: str | None, attempts: list[dict]) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "REPOSITORY_ACCESS_REQUIRED",
        "message": (
            "RepoGuard could not access this repository with the access granted "
            "so far. Grant any one of the following and resubmit — the scan "
            "will run on the repository you named."
        ),
        "unlock": [
            "Resubmit with a per-request read-only token for this repository "
            "(GitHub fine-grained PAT / GitHub App installation token, GitLab "
            "project access token, or Bitbucket app password). Tokens are used "
            "for this request only and are never stored or logged.",
            "Or resubmit with archive_b64: a zip or tar.gz of the repository "
            "contents (the universal fallback — works for any host, including "
            "self-hosted and offline repositories).",
            "Or make the repository public / grant the RepoGuard GitHub App "
            "installation access to it, then resubmit the URL.",
        ],
        "provider": provider,
        "attempts": attempts,
    }


# ─── Archive rung ─────────────────────────────────────────────────────────────

def _safe_member_path(name: str) -> str | None:
    normalized = name.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized or normalized.startswith("/") or ".." in normalized.split("/"):
        return None
    if re.match(r"^[A-Za-z]:", normalized):
        return None
    return normalized


def _snapshot_from_members(members: list[tuple[str, bytes]], repository_id: str) -> dict[str, Any]:
    # Strip a single common top-level directory (typical of repo archives).
    paths = [p for p, _ in members]
    if paths:
        first_segments = {p.split("/", 1)[0] for p in paths if "/" in p}
        if len(first_segments) == 1 and all("/" in p for p in paths):
            prefix = next(iter(first_segments)) + "/"
            members = [(p[len(prefix):], data) for p, data in members]

    coverage = {"files_examined": 0, "files_total": 0, "truncated": False,
                "skipped_binary": 0, "skipped_oversize": 0, "fetch_failed": 0}
    file_map: dict[str, str] = {}
    files: list[dict[str, Any]] = []
    total = 0
    seen = 0
    for path, data in members:
        if path.endswith("/") or "/.git/" in f"/{path}" or path.startswith(".git/"):
            continue
        seen += 1
        if _is_binary_path(path) or b"\x00" in data[:4096]:
            coverage["skipped_binary"] += 1
            continue
        if len(data) > MAX_FILE_BYTES:
            coverage["skipped_oversize"] += 1
            coverage["truncated"] = True
            continue
        if len(file_map) >= MAX_TREE_FILES or total + len(data) > MAX_TOTAL_BYTES:
            coverage["truncated"] = True
            continue
        text = data.decode("utf-8", errors="replace")
        total += len(data)
        file_map[path] = text
        files.append({
            "path": path, "size": len(data),
            "content_hash": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "content": text,
        })
    coverage["files_total"] = seen
    coverage["files_examined"] = len(file_map)
    digest = hashlib.sha256(
        "".join(sorted(f["content_hash"] for f in files)).encode()).hexdigest()
    return {
        "ok": True,
        "provider": "archive",
        "repository_id": repository_id,
        "repository_url": None,
        "default_branch": None,
        "commit_sha": None,
        "commit_timestamp": None,
        "visibility": "uploaded",
        "credentialed": False,
        "files": files,
        "file_map": file_map,
        "coverage": coverage,
        "metadata": {"adapter_version": "archive-1.0.0", "archive_digest": f"sha256:{digest}"},
    }


def _members_from_archive_bytes(raw: bytes) -> list[tuple[str, bytes]] | dict[str, Any]:
    """Parse zip/tar bytes into safe members, or return an error dict."""
    if len(raw) > MAX_ARCHIVE_BYTES:
        return {"ok": False, "error": "ARCHIVE_TOO_LARGE",
                "message": f"Archive exceeds {MAX_ARCHIVE_BYTES} bytes decoded."}
    if not raw:
        return {"ok": False, "error": "INVALID_ARCHIVE", "message": "Archive is empty."}

    members: list[tuple[str, bytes]] = []
    try:
        if zipfile.is_zipfile(io.BytesIO(raw)):
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                infos = zf.infolist()
                if len(infos) > MAX_ARCHIVE_MEMBERS:
                    return {"ok": False, "error": "ARCHIVE_TOO_LARGE", "message": "Archive has too many members."}
                for info in infos:
                    path = _safe_member_path(info.filename)
                    if path is None:
                        return {"ok": False, "error": "UNSAFE_ARCHIVE",
                                "message": "Archive contains a path-traversal member."}
                    if info.is_dir():
                        continue
                    if info.file_size > MAX_FILE_BYTES * 4:
                        members.append((path, b"x" * (MAX_FILE_BYTES + 1)))  # oversize marker
                        continue
                    members.append((path, zf.read(info)))
        else:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
                tar_members = tf.getmembers()
                if len(tar_members) > MAX_ARCHIVE_MEMBERS:
                    return {"ok": False, "error": "ARCHIVE_TOO_LARGE", "message": "Archive has too many members."}
                for member in tar_members:
                    path = _safe_member_path(member.name)
                    if path is None:
                        return {"ok": False, "error": "UNSAFE_ARCHIVE",
                                "message": "Archive contains a path-traversal member."}
                    if member.issym() or member.islnk():
                        return {"ok": False, "error": "UNSAFE_ARCHIVE",
                                "message": "Archive contains link members, which are not accepted."}
                    if not member.isfile():
                        continue
                    extracted = tf.extractfile(member)
                    members.append((path, extracted.read() if extracted else b""))
    except (zipfile.BadZipFile, tarfile.TarError, EOFError, OSError) as exc:
        return {"ok": False, "error": "INVALID_ARCHIVE",
                "message": f"Archive could not be read: {type(exc).__name__}."}
    if not members:
        return {"ok": False, "error": "INVALID_ARCHIVE", "message": "Archive contains no files."}
    return members


def snapshot_from_archive(archive_b64: str, repository_id: str = "uploaded-repository") -> dict[str, Any]:
    try:
        raw = base64.b64decode(archive_b64, validate=True)
    except Exception:
        return {"ok": False, "error": "INVALID_ARCHIVE", "message": "archive_b64 is not valid base64."}
    members = _members_from_archive_bytes(raw)
    if isinstance(members, dict):
        return members
    return _snapshot_from_members(members, repository_id)


# ─── Provider archive rung (GitLab / Bitbucket) ──────────────────────────────
#
# Dec 18 hosted re-probe: GitLab/Bitbucket smart-HTTP clone negotiation
# pauses exceed the git low-speed abort window and every clone attempt
# dies, while the providers' archive endpoints answer in 1–3 s. The
# archive rung downloads the provider's tar.gz snapshot over plain
# HTTPS (no pack negotiation), behind the same SSRF boundary as clone:
# every hop (initial + redirects) is destination-IP validated, HTTPS
# port 443 only, size-capped, and parsed by the same safe member
# parser as buyer-uploaded archives. Clone remains the fallback.

_ARCHIVE_PROVIDERS = {"gitlab", "bitbucket"}
_ARCHIVE_TIMEOUT_S = 60
_ARCHIVE_MAX_REDIRECTS = 3


def _provider_archive_url(provider: str, target: str, git_ref: str | None) -> tuple[str, str, str]:
    """Return (archive_url, repository_id, repository_url)."""
    from urllib.parse import quote

    ref = build_clone_url(provider, target)
    host = urlparse(ref.clone_url).hostname or ""
    sha = git_ref or "HEAD"
    if provider == "gitlab":
        project = quote(ref.repository_id, safe="")
        url = f"https://{host}/api/v4/projects/{project}/repository/archive.tar.gz?sha={quote(sha, safe='')}"
    elif provider == "bitbucket":
        url = f"https://{host}/{ref.repository_id}/get/{quote(sha, safe='')}.tar.gz"
    else:
        raise ValueError(f"provider {provider} has no archive rung")
    return url, ref.repository_id, ref.repository_url


def _download_archive(url: str, headers: dict[str, str]) -> bytes:
    """SSRF-bounded archive download: validate every hop, cap size."""
    import requests

    current = url
    for _hop in range(_ARCHIVE_MAX_REDIRECTS + 1):
        parsed = urlparse(current)
        if parsed.scheme != "https" or (parsed.port or 443) != 443 or not parsed.hostname:
            raise ValueError("Archive destination must be HTTPS port 443")
        _validate_destination_ips(parsed.hostname)
        resp = requests.get(current, headers=headers, timeout=_ARCHIVE_TIMEOUT_S,
                            stream=True, allow_redirects=False)
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = resp.headers.get("Location") or ""
            resp.close()
            if not location:
                raise RuntimeError("Archive redirect without Location")
            from urllib.parse import urljoin
            current = urljoin(current, location)
            continue
        if resp.status_code != 200:
            status = resp.status_code
            resp.close()
            raise RuntimeError(f"Archive download returned HTTP {status}")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(chunk_size=65536):
            total += len(chunk)
            if total > MAX_ARCHIVE_BYTES:
                resp.close()
                raise RuntimeError("ARCHIVE_TOO_LARGE")
            chunks.append(chunk)
        resp.close()
        return b"".join(chunks)
    raise RuntimeError("Archive download exceeded redirect limit")


def fetch_provider_archive(provider: str, target: str,
                           credentials: dict | None = None,
                           git_ref: str | None = None) -> dict[str, Any]:
    """Provider archive snapshot for GitLab/Bitbucket (Dec 18 fix)."""
    url, repository_id, repository_url = _provider_archive_url(provider, target, git_ref)
    headers = {"User-Agent": "RepoGuard/2.2", "Accept": "application/octet-stream"}
    auth = _auth_header(provider, credentials)
    if auth:
        headers["Authorization"] = auth.split(": ", 1)[1] if ": " in auth else auth
    raw = _download_archive(url, headers)
    members = _members_from_archive_bytes(raw)
    if isinstance(members, dict):
        return members
    snapshot = _snapshot_from_members(members, repository_id)
    snapshot["provider"] = provider
    snapshot["repository_url"] = repository_url
    snapshot["visibility"] = "authenticated" if auth else "public"
    snapshot["credentialed"] = bool(credentials)
    snapshot["metadata"] = {
        "adapter_version": f"{provider}-archive-1.0.0",
        "archive_digest": snapshot["metadata"]["archive_digest"],
        "archive_bytes": len(raw),
    }
    return snapshot


def snapshot_from_files(files: list[dict], repository_id: str = "inline-files") -> dict[str, Any]:
    members: list[tuple[str, bytes]] = []
    for item in files or []:
        path = _safe_member_path(str(item.get("path") or ""))
        if path is None:
            return {"ok": False, "error": "INVALID_FILES", "message": "A file path is unsafe or empty."}
        members.append((path, str(item.get("content") or "").encode("utf-8", errors="replace")))
    if not members:
        return {"ok": False, "error": "INVALID_FILES", "message": "No files supplied."}
    snapshot = _snapshot_from_members(members, repository_id)
    snapshot["provider"] = "inline_files"
    snapshot["metadata"] = {"adapter_version": "inline-files-1.0.0"}
    return snapshot


# ─── GitHub App installation-token minting (optional, server-configured) ─────

def mint_github_app_installation_token(installation_id: str) -> str | None:
    """Mint an installation token when the operator configured a GitHub App.

    Requires REPOGUARD_GITHUB_APP_ID + REPOGUARD_GITHUB_APP_PRIVATE_KEY_PEM
    in the server environment. Returns None when not configured; buyers may
    always supply an installation token directly instead.
    """
    import os
    import time

    app_id = os.environ.get("REPOGUARD_GITHUB_APP_ID", "").strip()
    pem = os.environ.get("REPOGUARD_GITHUB_APP_PRIVATE_KEY_PEM", "")
    if not app_id or not pem or not str(installation_id).isdigit():
        return None
    try:
        import requests
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        import json as _json

        def _b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

        now = int(time.time())
        header = _b64url(_json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        payload = _b64url(_json.dumps({"iat": now - 60, "exp": now + 540, "iss": app_id}).encode())
        signing_input = f"{header}.{payload}".encode()
        key = serialization.load_pem_private_key(pem.encode(), password=None)
        signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        jwt_token = f"{header}.{payload}.{_b64url(signature)}"
        resp = requests.post(
            f"https://api.github.com/app/installations/{installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {jwt_token}",
                     "Accept": "application/vnd.github+json",
                     "User-Agent": "RepoGuard/2.2"},
            timeout=10,
        )
        if resp.status_code != 201:
            return None
        return resp.json().get("token")
    except Exception:
        return None


# ─── The ladder ───────────────────────────────────────────────────────────────

def _resolve_credentials(credentials: dict | None) -> dict | None:
    if not credentials:
        return None
    creds = dict(credentials)
    if str(creds.get("kind") or "").lower() == "github_app_installation" and not creds.get("token"):
        minted = mint_github_app_installation_token(str(creds.get("installation_id") or ""))
        if minted:
            creds = {"kind": "github_app_installation_token", "token": minted}
    return creds if creds.get("token") else None


def resolve_and_scan(
    *,
    repo: str | None = None,
    provider: str | None = None,
    source_url: str | None = None,
    archive_b64: str | None = None,
    files: list[dict] | None = None,
    credentials: dict | None = None,
    git_ref: str | None = None,
) -> dict[str, Any]:
    """Walk the source-resolution ladder and return a canonical scan result.

    The result always carries `resolution: {rung, attempts}` so buyers and
    auditors can see exactly how the repository was reached. Failures return
    REPOSITORY_ACCESS_REQUIRED with unlock guidance (never a verdict).
    """
    creds = _resolve_credentials(credentials)
    attempts: list[dict] = []

    def _attempt(rung: str, outcome: str, detail: str = "") -> None:
        attempts.append({"rung": rung, "outcome": outcome,
                         "detail": redact(detail, creds)[:200]})

    # Rung 1: archive upload (universal fallback).
    if archive_b64:
        snapshot = snapshot_from_archive(archive_b64, repository_id=repo or "uploaded-repository")
        if snapshot.get("ok"):
            _attempt("archive_upload", "ok")
            result = scan_snapshot(snapshot)
            result["resolution"] = {"rung": "archive_upload", "attempts": attempts}
            return result
        _attempt("archive_upload", "failed", snapshot.get("message") or snapshot.get("error"))
        return {**snapshot, "resolution": {"rung": None, "attempts": attempts}}

    # Rung 1b: inline files (buyer already holds the contents).
    if files:
        snapshot = snapshot_from_files(files, repository_id=repo or "inline-files")
        if snapshot.get("ok"):
            _attempt("inline_files", "ok")
            result = scan_snapshot(snapshot)
            result["resolution"] = {"rung": "inline_files", "attempts": attempts}
            return result
        _attempt("inline_files", "failed", snapshot.get("message") or "")
        return {**snapshot, "resolution": {"rung": None, "attempts": attempts}}

    target = (source_url or repo or "").strip()
    if not target:
        return {
            "ok": False, "error": "INVALID_INPUT",
            "message": "Provide repo, source_url, archive_b64, or files.",
            "resolution": {"rung": None, "attempts": attempts},
        }

    is_url = target.lower().startswith(("https://", "http://"))
    detected = detect_provider_from_url(target) if is_url else None
    declared = normalize_provider_key(provider) if provider else None

    # Host auto-detection with explicit mismatch rejection (fix #5): a URL
    # whose host belongs to provider X is never scanned as provider Y.
    if is_url and detected and declared and declared not in {detected, "generic_git"}:
        return {
            "ok": False, "error": "HOST_MISMATCH",
            "message": redact(
                f"URL host belongs to provider '{detected}' but provider "
                f"'{declared}' was declared. Resubmit with provider='{detected}' "
                "or omit provider for auto-detection; the repository you named "
                "is the only one that will be scanned.", creds),
            "resolution": {"rung": None, "attempts": attempts},
        }

    effective_provider = declared or detected or ("generic_git" if is_url else "github")

    # Rung 1c: provider archive download (GitLab/Bitbucket). Plain
    # HTTPS tar.gz snapshot — no smart-HTTP pack negotiation, so the
    # negotiation-pause failure class that killed hosted GitLab/
    # Bitbucket clones (Dec 18 re-probe) cannot occur. Falls through
    # to the clone ladder on any failure.
    if effective_provider in _ARCHIVE_PROVIDERS:
        try:
            snapshot = fetch_provider_archive(
                effective_provider, target, credentials=creds, git_ref=git_ref)
            if snapshot.get("ok"):
                _attempt("provider_archive", "ok")
                result = scan_snapshot(snapshot)
                result["resolution"] = {"rung": "provider_archive", "attempts": attempts}
                return result
            _attempt("provider_archive", "failed",
                     snapshot.get("message") or snapshot.get("error") or "")
        except ValueError as exc:
            _attempt("provider_archive", "rejected", str(exc))
        except Exception as exc:  # download/parse failure → clone ladder
            _attempt("provider_archive", "failed", f"{type(exc).__name__}: {exc}")

    # Rungs 2-4: provider clone (credentialed → public → generic).
    rungs: list[tuple[str, str, dict | None]] = []
    if creds:
        rungs.append(("provider_clone_credentialed", effective_provider, creds))
    rungs.append(("provider_clone_public", effective_provider, None))
    if is_url and effective_provider != "generic_git":
        rungs.append(("generic_git_clone", "generic_git", creds))

    last_error: dict | None = None
    for rung_name, rung_provider, rung_creds in rungs:
        try:
            snapshot = fetch_snapshot(
                rung_provider, target, CORE_FILES,
                credentials=rung_creds, git_ref=git_ref)
        except ValueError as exc:
            _attempt(rung_name, "rejected", str(exc))
            last_error = {"ok": False, "error": "UNSAFE_REPOSITORY_DESTINATION",
                          "message": redact(str(exc), creds)}
            continue
        except (TimeoutError, RuntimeError) as exc:
            _attempt(rung_name, "failed", str(exc))
            last_error = {"ok": False, "error": "PROVIDER_TIMEOUT",
                          "message": redact(str(exc), creds)}
            continue
        if snapshot.get("ok"):
            _attempt(rung_name, "ok")
            result = scan_snapshot(snapshot)
            result["resolution"] = {"rung": rung_name, "attempts": attempts}
            return result
        _attempt(rung_name, "failed", snapshot.get("message") or snapshot.get("error") or "")
        last_error = snapshot

    # Rung 5: GitHub API (token-aware; private allowed with token).
    if effective_provider == "github" or detected == "github":
        token = None
        if creds and str(creds.get("kind") or "token").lower() in {
                "token", "github_app_installation_token", "bearer"}:
            token = str(creds.get("token") or "") or None
        api_result = scan_repo(target, token=token)
        if api_result.get("ok"):
            _attempt("github_api", "ok")
            api_result["resolution"] = {"rung": "github_api", "attempts": attempts}
            return api_result
        _attempt("github_api", "failed", api_result.get("message") or "")
        last_error = api_result

    guidance = _unlock_guidance(effective_provider, attempts)
    if last_error and last_error.get("error") == "UNSAFE_REPOSITORY_DESTINATION":
        guidance["error"] = "UNSAFE_REPOSITORY_DESTINATION"
        guidance["message"] = (
            "The repository destination was rejected by the outbound safety "
            "policy (public HTTPS destinations only). " + guidance["message"])
    guidance["resolution"] = {"rung": None, "attempts": attempts}
    return guidance
