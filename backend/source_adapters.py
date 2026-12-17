from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class RepositoryRef:
    provider: str
    repository_id: str
    repository_url: str
    clone_url: str


_PROVIDER_CAPABILITIES: dict[str, dict[str, Any]] = {
    "github": {"status": "active", "adapter_version": "github-git-1.1.0", "public_scan": True, "auth_optional": True},
    "gitlab": {"status": "active", "adapter_version": "gitlab-git-1.1.0", "public_scan": True, "auth_optional": True},
    "bitbucket": {"status": "active", "adapter_version": "bitbucket-git-1.1.0", "public_scan": True, "auth_optional": True},
    "azure_devops": {"status": "active", "adapter_version": "azure-devops-git-1.1.0", "public_scan": True, "auth_optional": True},
    "gitea": {"status": "active", "adapter_version": "gitea-git-1.1.0", "public_scan": True, "requires_full_url": True, "auth_optional": True},
    "gogs": {"status": "active", "adapter_version": "gogs-git-1.1.0", "public_scan": True, "requires_full_url": True, "auth_optional": True},
    "codeberg": {"status": "active", "adapter_version": "codeberg-git-1.1.0", "public_scan": True, "auth_optional": True},
    "aws_codecommit": {"status": "active", "adapter_version": "aws-codecommit-git-1.1.0", "public_scan": False, "auth_required": True},
    "google_cloud_source_repositories": {"status": "active", "adapter_version": "gcp-csr-git-1.1.0", "public_scan": False, "auth_required": True, "service_state": "end_of_sale"},
    "sourcehut": {"status": "active", "adapter_version": "sourcehut-git-1.1.0", "public_scan": True, "auth_optional": True},
    "onedev": {"status": "active", "adapter_version": "onedev-git-1.1.0", "public_scan": True, "requires_full_url": True, "auth_optional": True},
    "sourceforge": {"status": "active", "adapter_version": "sourceforge-git-1.1.0", "public_scan": True, "auth_optional": True},
    "generic_git": {"status": "active", "adapter_version": "generic-git-1.0.0", "public_scan": True, "requires_full_url": True, "auth_optional": True},
    "archive": {"status": "active", "adapter_version": "archive-1.0.0", "public_scan": True, "requires_full_url": False, "auth_optional": True},
}

_HOST_PROVIDER = {
    "github.com": "github", "www.github.com": "github",
    "gitlab.com": "gitlab",
    "bitbucket.org": "bitbucket",
    "dev.azure.com": "azure_devops",
    "codeberg.org": "codeberg",
    "git.sr.ht": "sourcehut",
    "git.code.sf.net": "sourceforge",
    "source.developers.google.com": "google_cloud_source_repositories",
}


def detect_provider_from_url(url: str) -> str | None:
    """Auto-detect the provider from a URL host (audit fix #5).

    Returns None when the host is not a known provider host; the caller
    then treats the input as generic HTTPS git (self-hosted GitLab/Gitea/
    any public git host) rather than guessing a provider.
    """
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if not host:
        return None
    if re.fullmatch(r"git-codecommit\.[a-z0-9-]+\.amazonaws\.com", host):
        return "aws_codecommit"
    return _HOST_PROVIDER.get(host)

_ALIASES = {
    "azure": "azure_devops",
    "azure_repos": "azure_devops",
    "azuredevops": "azure_devops",
    "google_cloud_source_repository": "google_cloud_source_repositories",
    "google_cloud_source_repos": "google_cloud_source_repositories",
    "gcp_source_repositories": "google_cloud_source_repositories",
    "gcp_csr": "google_cloud_source_repositories",
    "source_hut": "sourcehut",
    "aws_code_commit": "aws_codecommit",
}

_PROVIDER_WORKFLOW_PATHS: dict[str, list[str]] = {
    "github": [".github/workflows"],
    "gitlab": [".gitlab-ci.yml"],
    "bitbucket": ["bitbucket-pipelines.yml"],
    "azure_devops": ["azure-pipelines.yml", ".azure-pipelines"],
    "gitea": [".gitea/workflows"],
    "gogs": [".gitea/workflows"],
    "codeberg": [".forgejo/workflows", ".gitea/workflows"],
    "aws_codecommit": ["buildspec.yml", "buildspec.yaml"],
    "google_cloud_source_repositories": ["cloudbuild.yaml", "cloudbuild.yml"],
    "sourcehut": [".builds"],
    "onedev": [".onedev-buildspec.yml", ".onedev-buildspec.yaml"],
    "sourceforge": [],
}

_PROVIDER_HOSTS = {
    "github": {"github.com"},
    "gitlab": {"gitlab.com"},
    "bitbucket": {"bitbucket.org"},
    "azure_devops": {"dev.azure.com"},
    "codeberg": {"codeberg.org"},
    "google_cloud_source_repositories": {"source.developers.google.com"},
    "sourcehut": {"git.sr.ht"},
    "sourceforge": {"git.code.sf.net"},
}

_SELF_HOSTED = {"gitea", "gogs", "onedev"}


def normalize_provider_key(provider: str) -> str:
    key = re.sub(r"[^a-z0-9]+", "_", (provider or "github").strip().lower()).strip("_")
    return _ALIASES.get(key, key)


def provider_capabilities() -> dict[str, dict[str, Any]]:
    return {k: dict(v) for k, v in _PROVIDER_CAPABILITIES.items()}


def adapter_version(provider: str) -> str:
    key = normalize_provider_key(provider)
    if key not in _PROVIDER_CAPABILITIES:
        raise ValueError(f"Unsupported provider: {provider}")
    return str(_PROVIDER_CAPABILITIES[key]["adapter_version"])


def _public_preview_only() -> bool:
    return os.getenv("REPOGUARD_PUBLIC_PREVIEW_ONLY", "1").strip().lower() not in {
        "0", "false", "no", "off"
    }


def _strip_git_suffix(value: str) -> str:
    return value[:-4] if value.endswith(".git") else value


def _id_from_url(url: str) -> str:
    p = urlparse(url)
    path = p.path.strip("/")
    if "/_git/" in path:
        org_project, repo = path.split("/_git/", 1)
        return f"{org_project}/{_strip_git_suffix(repo)}"
    if path.startswith("p/") and p.netloc == "git.code.sf.net":
        return path[2:]
    if path.startswith("v1/repos/") and "git-codecommit." in p.netloc:
        region = p.netloc.split("git-codecommit.", 1)[1].split(".amazonaws.com", 1)[0]
        return f"{region}/{path.split('/', 2)[2]}"
    if path.startswith("p/") and p.netloc == "source.developers.google.com":
        m = re.match(r"p/([^/]+)/r/(.+)$", path)
        if m:
            return f"{m.group(1)}/{_strip_git_suffix(m.group(2))}"
    parts = path.split("/")
    if p.netloc == "git.sr.ht" and len(parts) >= 2:
        return f"{parts[-2].lstrip('~')}/{_strip_git_suffix(parts[-1])}"
    if len(parts) >= 2:
        return f"{parts[-2]}/{_strip_git_suffix(parts[-1])}"
    return _strip_git_suffix(path)


def _is_forbidden_ip(value: str) -> bool:
    # PR #3 network-policy reconciliation: only globally routable addresses
    # are allowed. is_global is stricter than the private/loopback list
    # (covers CGNAT, documentation ranges, etc.).
    ip = ipaddress.ip_address(value.split("%", 1)[0])
    return (
        not ip.is_global
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _resolve_host_ips(host: str) -> set[str]:
    try:
        return {item[4][0] for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise ValueError("Repository host could not be resolved") from exc


def _validate_destination_ips(host: str) -> None:
    try:
        if _is_forbidden_ip(host):
            raise ValueError("Repository destination resolves to a private or reserved network")
        return
    except ValueError as exc:
        if "private or reserved" in str(exc):
            raise
    # Egress-proxy posture: when the operator routes outbound HTTPS through
    # a CONNECT proxy (REPOGUARD_TRUSTED_PROXY_EGRESS=1), local DNS answers
    # are proxy-synthetic and meaningless; the proxy resolves the name and
    # TLS validates the certificate for the exact hostname. The exemption
    # applies ONLY to fixed known-provider hosts — generic/self-hosted
    # hosts always get full destination-IP validation.
    if os.getenv("REPOGUARD_TRUSTED_PROXY_EGRESS") == "1" and host in {
        h for hosts in _PROVIDER_HOSTS.values() for h in hosts
    }:
        return
    for value in _resolve_host_ips(host):
        if _is_forbidden_ip(value):
            raise ValueError("Repository destination resolves to a private or reserved network")


def _provider_host_matches(provider: str, host: str) -> bool:
    if provider == "aws_codecommit":
        return bool(re.fullmatch(r"git-codecommit\.[a-z0-9-]+\.amazonaws\.com", host))
    return host in _PROVIDER_HOSTS.get(provider, set())


def _validate_full_clone_url(provider: str, url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("Repository clone URLs must use HTTPS")
    if parsed.username or parsed.password:
        raise ValueError("Repository URLs must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Repository URLs must not contain query parameters or fragments")
    try:
        port = parsed.port or 443
    except ValueError as exc:
        raise ValueError("Repository URL contains an invalid port") from exc
    if port != 443:
        raise ValueError("Repository destination must use HTTPS port 443")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("Repository URL must contain a hostname")
    try:
        if _is_forbidden_ip(host):
            raise ValueError("Repository destination resolves to a private or reserved network")
    except ValueError as exc:
        if "private or reserved" in str(exc):
            raise
    if provider in _SELF_HOSTED:
        if os.getenv("REPOGUARD_ALLOW_SELF_HOSTED_PROVIDERS") != "1":
            raise ValueError("self-hosted provider URLs are disabled for the public launch profile")
        _validate_destination_ips(host)
        return
    if provider == "generic_git":
        # Any public HTTPS git host (self-hosted GitLab/Gitea/Forgejo/…).
        # SSRF validation is the boundary: public IPs only, port 443,
        # no embedded credentials, redirects disabled at clone time.
        _validate_destination_ips(host)
        return
    if provider == "gitlab" and host != "gitlab.com":
        # Self-hosted GitLab: allowed through the same SSRF boundary.
        _validate_destination_ips(host)
        return
    if not _provider_host_matches(provider, host):
        raise ValueError("Repository URL host does not match provider")


def build_clone_url(provider: str, repo_input: str) -> RepositoryRef:
    key = normalize_provider_key(provider)
    if key not in _PROVIDER_CAPABILITIES:
        raise ValueError(f"Unsupported provider: {provider}")

    raw = (repo_input or "").strip().rstrip("/")
    if not raw:
        raise ValueError("Repository is required")

    if raw.startswith(("https://", "http://")):
        _validate_full_clone_url(key, raw)
        repo_id = _id_from_url(raw)
        return RepositoryRef(key, repo_id, _strip_git_suffix(raw), raw)

    raw = raw.removesuffix(".git").strip("/")
    if key == "github":
        clone_url = f"https://github.com/{raw}.git"
    elif key == "gitlab":
        clone_url = f"https://gitlab.com/{raw}.git"
    elif key == "bitbucket":
        clone_url = f"https://bitbucket.org/{raw}.git"
    elif key == "codeberg":
        clone_url = f"https://codeberg.org/{raw}.git"
    elif key == "azure_devops":
        parts = raw.split("/")
        if len(parts) != 3:
            raise ValueError("Azure DevOps shorthand must be org/project/repo or a full clone URL")
        clone_url = f"https://dev.azure.com/{parts[0]}/{parts[1]}/_git/{parts[2]}"
    elif key == "sourcehut":
        parts = raw.split("/", 1)
        if len(parts) != 2:
            raise ValueError("SourceHut shorthand must be user/repo or a full clone URL")
        clone_url = f"https://git.sr.ht/~{parts[0].lstrip('~')}/{parts[1]}"
    elif key == "sourceforge":
        parts = raw.split("/", 1)
        if len(parts) != 2:
            raise ValueError("SourceForge shorthand must be project/repo or a full clone URL")
        clone_url = f"https://git.code.sf.net/p/{parts[0]}/{parts[1]}"
    elif key == "aws_codecommit":
        parts = raw.split("/", 1)
        if len(parts) != 2:
            raise ValueError("AWS CodeCommit shorthand must be region/repo or a full clone URL")
        clone_url = f"https://git-codecommit.{parts[0]}.amazonaws.com/v1/repos/{parts[1]}"
    elif key == "google_cloud_source_repositories":
        parts = raw.split("/", 1)
        if len(parts) != 2:
            raise ValueError("Google Cloud Source Repositories shorthand must be project/repo or a full clone URL")
        clone_url = f"https://source.developers.google.com/p/{parts[0]}/r/{parts[1]}"
    elif key in _SELF_HOSTED or key in {"generic_git", "archive"}:
        raise ValueError(f"{key} requires the full HTTPS clone URL (or an archive upload)")
    else:
        raise ValueError(f"Unsupported provider: {provider}")

    return RepositoryRef(key, raw, _strip_git_suffix(clone_url), clone_url)


def _basic_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return f"Authorization: Basic {token}"


def _per_request_auth_header(provider: str, credentials: dict | None) -> str | None:
    """Build an auth header from buyer-supplied per-request credentials.

    Credentials live only in this call's memory: they are passed to git via
    host-scoped GIT_CONFIG env, never written to disk, never logged, and
    redacted from every error path (see source_resolution.redact).
    """
    if not credentials:
        return None
    kind = str(credentials.get("kind") or "token").strip().lower()
    token = str(credentials.get("token") or "")
    username = str(credentials.get("username") or "")
    if not token:
        return None
    key = normalize_provider_key(provider)
    if kind in {"github_app_installation_token", "bearer"}:
        return f"Authorization: Bearer {token}"
    if kind == "app_password":
        return _basic_header(username, token) if username else None
    # kind == "token" (PAT / OAuth token): provider username conventions.
    if key == "github":
        return _basic_header("x-access-token", token)
    if key == "gitlab":
        return _basic_header("oauth2", token)
    if key == "bitbucket":
        return _basic_header(username, token) if username else _basic_header("x-token-auth", token)
    if key == "azure_devops":
        return _basic_header("", token)
    return _basic_header(username or "oauth2", token)


def _auth_header(provider: str, credentials: dict | None = None) -> str | None:
    per_request = _per_request_auth_header(provider, credentials)
    if per_request:
        return per_request
    key = normalize_provider_key(provider)
    capability = _PROVIDER_CAPABILITIES.get(key) or {}
    if _public_preview_only() and capability.get("auth_optional"):
        return None
    if key == "github":
        token = os.getenv("GITHUB_PERSONAL_ACCESS_TOKEN") or os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        return _basic_header("x-access-token", token) if token else None
    if key == "gitlab":
        token = os.getenv("REPOGUARD_GITLAB_TOKEN") or os.getenv("GITLAB_TOKEN")
        return _basic_header("oauth2", token) if token else None
    if key == "bitbucket":
        user = os.getenv("REPOGUARD_BITBUCKET_USERNAME")
        secret = os.getenv("REPOGUARD_BITBUCKET_APP_PASSWORD") or os.getenv("REPOGUARD_BITBUCKET_TOKEN")
        return _basic_header(user, secret) if user and secret else None
    if key == "azure_devops":
        token = os.getenv("REPOGUARD_AZURE_DEVOPS_PAT")
        return _basic_header("", token) if token else None
    if key in {"gitea", "gogs", "codeberg", "onedev"}:
        prefix = key.upper()
        token = os.getenv(f"REPOGUARD_{prefix}_TOKEN")
        user = os.getenv(f"REPOGUARD_{prefix}_USERNAME", "oauth2")
        return _basic_header(user, token) if token else None
    if key == "aws_codecommit":
        user = os.getenv("REPOGUARD_AWS_CODECOMMIT_USERNAME")
        password = os.getenv("REPOGUARD_AWS_CODECOMMIT_PASSWORD")
        return _basic_header(user, password) if user and password else None
    if key == "google_cloud_source_repositories":
        token = os.getenv("REPOGUARD_GCP_OAUTH_TOKEN")
        return f"Authorization: Bearer {token}" if token else None
    if key == "sourcehut":
        token = os.getenv("REPOGUARD_SOURCEHUT_TOKEN")
        return f"Authorization: Bearer {token}" if token else None
    return None


def credentials_configured(provider: str) -> bool:
    key = normalize_provider_key(provider)
    caps = _PROVIDER_CAPABILITIES.get(key)
    if not caps:
        return False
    return not caps.get("auth_required") or _auth_header(key) is not None


def _git_env(provider: str, clone_url: str | None = None, credentials: dict | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = "https"
    header = _auth_header(provider, credentials)
    configs: list[tuple[str, str]] = []
    if header and clone_url:
        parsed = urlparse(clone_url)
        host = parsed.hostname
        if not host:
            raise ValueError("Repository URL must contain a hostname")
        configs.append((f"http.https://{host}/.extraHeader", header))
    if clone_url:
        configs.append(("http.followRedirects", "false"))
    if configs:
        env["GIT_CONFIG_COUNT"] = str(len(configs))
        for index, (key, value) in enumerate(configs):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _run_git(
    args: list[str],
    provider: str,
    timeout: int = 20,
    cwd: str | None = None,
    text: bool = True,
    clone_url: str | None = None,
    credentials: dict | None = None,
):
    if clone_url:
        parsed = urlparse(clone_url)
        host = parsed.hostname
        if not host:
            raise ValueError("Repository URL must contain a hostname")
        # Re-validate immediately before the outbound connection (narrows
        # the DNS-rebinding TOCTOU window; redirects stay disabled and TLS
        # hostname verification still applies at connect time).
        _validate_destination_ips(host)
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=_git_env(provider, clone_url, credentials),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
            text=text,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("Git executable is not installed in the RepoGuard runtime") from exc
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Repository provider timed out") from exc


def repo_head_identity(provider: str, repo_input: str, credentials: dict | None = None) -> tuple[str, str | None, str]:
    ref = build_clone_url(provider, repo_input)
    proc = _run_git(
        ["ls-remote", ref.clone_url, "HEAD"],
        ref.provider,
        timeout=90,
        clone_url=ref.clone_url,
        credentials=credentials,
    )
    if proc.returncode != 0:
        return f"{ref.provider}:{ref.repository_id}", None, ref.repository_url
    line = (proc.stdout or "").strip().splitlines()
    head = line[0].split()[0] if line and line[0].split() else None
    return f"{ref.provider}:{ref.repository_id}", head, ref.repository_url


def _list_paths(repo_dir: str, provider: str, prefix: str) -> list[str]:
    proc = _run_git(["-C", repo_dir, "ls-tree", "-r", "--name-only", "HEAD", "--", prefix], provider, timeout=8)
    if proc.returncode != 0:
        return []
    return [p.strip() for p in (proc.stdout or "").splitlines() if p.strip()][:25]


def _git_show(repo_dir: str, provider: str, path: str, max_bytes: int = 1_000_000) -> str | None:
    proc = _run_git(["-C", repo_dir, "show", f"HEAD:{path}"], provider, timeout=8, text=False)
    if proc.returncode != 0:
        return None
    data = proc.stdout or b""
    if len(data) > max_bytes:
        return None
    return data.decode("utf-8", errors="replace")


MAX_TREE_FILES = 1500
MAX_FILE_BYTES = 512_000
MAX_TOTAL_BYTES = 25_000_000
MAX_CLONE_BYTES = 300_000_000
_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".jar", ".class", ".so", ".dll", ".exe", ".bin", ".woff", ".woff2",
    ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".pyc", ".o", ".a", ".dylib",
    ".db", ".sqlite", ".sqlite3", ".parquet", ".npy", ".npz",
}


def _is_binary_path(path: str) -> bool:
    lower = path.lower()
    return any(lower.endswith(ext) for ext in _BINARY_EXTENSIONS)


def _collect_tree_files(repo_dir: str, provider: str, core_files: list[str]):
    """Enumerate the full tree and read text files within caps (fix #2).

    Returns (file_map, files_meta, coverage). Priority order: core/config/CI
    paths first, then root files, then the rest — so truncation still sees
    the highest-signal files, and truncation is reported, never hidden.
    """
    proc = _run_git(["-C", repo_dir, "ls-tree", "-r", "-z", "--format=%(objectsize) %(path)", "HEAD"], provider, timeout=20, text=False)
    entries: list[tuple[str, int]] = []
    if proc.returncode == 0:
        for chunk in (proc.stdout or b"").split(b"\x00"):
            if not chunk.strip():
                continue
            size_s, _, path_b = chunk.partition(b" ")
            try:
                size = int(size_s)
            except ValueError:
                size = 0
            entries.append((path_b.decode("utf-8", errors="replace"), size))
    workflow_prefixes = tuple(_PROVIDER_WORKFLOW_PATHS.get(provider, [])) + (".github/workflows/", ".circleci/")
    core_set = set(core_files)

    def _priority(entry):
        path = entry[0]
        if path in core_set or path.startswith(workflow_prefixes):
            return 0
        if "/" not in path:
            return 1
        return 2

    ordered = sorted(entries, key=_priority)
    coverage = {"files_examined": 0, "files_total": len(entries), "truncated": False,
                "skipped_binary": 0, "skipped_oversize": 0, "fetch_failed": 0}
    file_map: dict[str, str] = {}
    files_meta: list[dict[str, Any]] = []
    total_bytes = 0
    for path, size in ordered:
        if _is_binary_path(path):
            coverage["skipped_binary"] += 1
            continue
        if size > MAX_FILE_BYTES:
            coverage["skipped_oversize"] += 1
            coverage["truncated"] = True
            continue
        if len(file_map) >= MAX_TREE_FILES or total_bytes + size > MAX_TOTAL_BYTES:
            coverage["truncated"] = True
            continue
        content = _git_show(repo_dir, provider, path, max_bytes=MAX_FILE_BYTES)
        if content is None:
            coverage["fetch_failed"] += 1
            coverage["truncated"] = True
            continue
        if "\x00" in content[:4096]:
            coverage["skipped_binary"] += 1
            continue
        encoded = content.encode("utf-8", errors="replace")
        total_bytes += len(encoded)
        file_map[path] = content
        files_meta.append({
            "path": path,
            "size": len(encoded),
            "content_hash": f"sha256:{hashlib.sha256(encoded).hexdigest()}",
            "content": content,
        })
    coverage["files_examined"] = len(file_map)
    return file_map, files_meta, coverage


def fetch_snapshot(provider: str, repo_input: str, core_files: list[str],
                   credentials: dict | None = None, git_ref: str | None = None) -> dict[str, Any]:
    ref = build_clone_url(provider, repo_input)
    capability = _PROVIDER_CAPABILITIES[ref.provider]
    if capability.get("auth_required") and not _auth_header(ref.provider, credentials):
        return {
            "ok": False,
            "error": "PROVIDER_AUTH_REQUIRED",
            "provider": ref.provider,
            "repository": ref.repository_id,
            "repository_url": ref.repository_url,
            "message": f"{ref.provider} adapter is active but this repository host requires configured credentials.",
        }

    with tempfile.TemporaryDirectory(prefix="repoguard-") as tmp:
        repo_dir = str(Path(tmp) / "repo")
        clone_args = ["clone", "--depth", "1", "--filter=blob:none", "--no-checkout", "--single-branch"]
        if git_ref:
            if not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", git_ref) or ".." in git_ref:
                return {
                    "ok": False, "error": "INVALID_REPOSITORY_REF",
                    "provider": ref.provider, "repository": ref.repository_id,
                    "repository_url": ref.repository_url,
                    "message": "Requested git ref is not a valid branch/tag name.",
                }
            clone_args += ["--branch", git_ref]
        clone_args += [ref.clone_url, repo_dir]
        try:
            clone = _run_git(
                clone_args,
                ref.provider,
                timeout=120,
                clone_url=ref.clone_url,
                credentials=credentials,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "error": "UNSAFE_REPOSITORY_DESTINATION",
                "provider": ref.provider,
                "repository": ref.repository_id,
                "repository_url": ref.repository_url,
                "message": str(exc),
            }
        if clone.returncode != 0:
            return {
                "ok": False,
                "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
                "provider": ref.provider,
                "repository": ref.repository_id,
                "repository_url": ref.repository_url,
                "message": "Repository could not be fetched with the configured provider adapter.",
            }

        head_proc = _run_git(["-C", repo_dir, "rev-parse", "HEAD"], ref.provider, timeout=5)
        head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else None
        branch_proc = _run_git(["-C", repo_dir, "branch", "--show-current"], ref.provider, timeout=5)
        default_branch = (branch_proc.stdout or "").strip() or "HEAD"
        ts_proc = _run_git(["-C", repo_dir, "show", "-s", "--format=%cI", "HEAD"], ref.provider, timeout=5)
        commit_timestamp = (ts_proc.stdout or "").strip() if ts_proc.returncode == 0 else None

        file_map, files, coverage = _collect_tree_files(repo_dir, ref.provider, core_files)

        return {
            "ok": True,
            "provider": ref.provider,
            "repository_id": ref.repository_id,
            "repository_url": ref.repository_url,
            "default_branch": default_branch,
            "commit_sha": head_sha,
            "commit_timestamp": commit_timestamp,
            "visibility": "authenticated" if _auth_header(ref.provider, credentials) else "public",
            "credentialed": bool(credentials),
            "files": files,
            "file_map": file_map,
            "coverage": coverage,
            "metadata": {"adapter_version": adapter_version(ref.provider)},
        }
