"""
RepoGuard real-scan engine.

Pure deterministic checks against public GitHub repositories using only the
unauthenticated GitHub Contents API (no token required, no AI calls).

All checks are idempotent: same repo + same default branch HEAD → same findings,
score, and gates. Designed to be safe to call from a sync FastAPI handler
(FastAPI runs `def` endpoints in a threadpool).
"""

from __future__ import annotations

import os
import re
import json
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

import requests

from file_classification import (
    BINARY_KNOWN, EMBEDDED, EXECUTABLE, TEXT, BINARY_UNKNOWN,
    classify_by_extension, classify_content, coverage_note,
    new_coverage, record_binary,
)

GITHUB_API = "https://api.github.com"
TIMEOUT = 8

SEVERITY_WEIGHTS = {"critical": 25, "high": 15, "medium": 8, "low": 3}

RULES_EXECUTED = 17  # number of distinct check categories in the engine

CORE_FILES = [
    "package.json", "pnpm-lock.yaml", "package-lock.json", "yarn.lock",
    "README.md", "readme.md", "Readme.md",
    ".env", ".env.example", ".env.sample",
    "Dockerfile", ".replit", "replit.nix",
    "vite.config.ts", "vite.config.js", "vite.config.mjs",
    "tsconfig.json",
    "requirements.txt", "pyproject.toml", "Pipfile",
]

# Token-shaped patterns. Conservative: each pattern is the documented prefix
# plus a length floor so we don't fire on sample placeholders like "sk-xxx".
SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9]{20,}"),                            "OpenAI API key"),
    (re.compile(r"ghp_[A-Za-z0-9]{30,}"),                           "GitHub personal access token"),
    (re.compile(r"gho_[A-Za-z0-9]{30,}"),                           "GitHub OAuth token"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),                   "GitHub fine-grained PAT"),
    (re.compile(r"xoxb-[A-Za-z0-9-]{20,}"),                         "Slack bot token"),
    (re.compile(r"AKIA[0-9A-Z]{16}"),                               "AWS access key ID"),
    (re.compile(r"AIza[A-Za-z0-9_-]{35}"),                          "Google API key"),
    (re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |)PRIVATE KEY-----"),
                                                                     "Private key block"),
]

# Patterns that indicate unsafe dynamic execution.
UNSAFE_PATTERNS = [
    (re.compile(r"\beval\s*\("),                                "eval()",                    "high"),
    (re.compile(r"\bexec\s*\("),                                "exec()",                    "high"),
    (re.compile(r"shell\s*=\s*True"),                           "shell=True",                "high"),
    (re.compile(r"child_process\.(?:exec|spawn)\s*\("),         "child_process.exec/spawn",  "medium"),
    (re.compile(r"\brm\s+-rf\s+/(?:\s|\"|'|$)"),               "rm -rf /",                  "critical"),
    (re.compile(r"curl\b[^\n]*\|\s*(?:bash|sh)\b"),             "curl | sh",                 "high"),
    (re.compile(r"wget\b[^\n]*\|\s*(?:bash|sh)\b"),             "wget | sh",                 "high"),
]

# Generic hardcoded-credential assignment (audit fix #3). Values that look
# like placeholders or live in test/fixture paths are suppressed below so
# lookalikes (audit good-03) do not false-block clean repos.
GENERIC_SECRET_RE = re.compile(
    r"(?i)[A-Za-z0-9_]*(?:api[_-]?key|secret|password|passwd|pwd|token|auth[_-]?key|access[_-]?key|private[_-]?key)\b"
    r"\s*[:=]\s*['\"]([^'\"]{8,})['\"]"
)
_PLACEHOLDER_VALUE_RE = re.compile(
    r"(?i)(your[-_ ]|placeholder|example|sample|dummy|fake|test|mock|changeme|"
    r"replace[-_ ]?me|insert|xxx+|<[^>]+>|\$\{|process\.env|os\.environ|getenv|"
    r"hunter2|password123|letmein|redacted|not[-_ ]?a[-_ ]?real)"
)
_TEST_PATH_RE = re.compile(
    r"(?i)(^|/)(tests?|__tests__|fixtures?|mocks?|examples?|samples?|specs?|testdata)(/|$)"
    r"|(_test|\.test|\.spec|_spec)\.[a-z0-9]+$"
)
_COMMENT_LINE_RE = re.compile(r"^\s*(//|#|\*|/\*|<!--|--|;)")

# TLS verification disabled (audit fix #3; stand-in RG-NET-001 parity).
TLS_DISABLED_PATTERNS = [
    (re.compile(r"rejectUnauthorized\s*:\s*false"), "rejectUnauthorized: false"),
    (re.compile(r"verify\s*=\s*False"), "verify=False"),
    (re.compile(r"_create_unverified_context"), "ssl unverified context"),
    (re.compile(r"CURLOPT_SSL_VERIFYPEER\s*,\s*(?:false|0)"), "CURLOPT_SSL_VERIFYPEER off"),
    (re.compile(r"InsecureSkipVerify\s*:\s*true"), "InsecureSkipVerify: true"),
]

# Multi-line command-injection shape: child_process imported in the file and
# an exec/spawn call built with concatenation/interpolation anywhere in it.
_CHILD_PROCESS_IMPORT_RE = re.compile(r"child_process")
_EXEC_INTERPOLATION_RE = re.compile(
    r"\b(?:exec|execSync|spawn|spawnSync)\s*\([^)]*(?:\+|\$\{|%s|\.format\()"
)


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH_RE.search(path or ""))


def _strip_comment_lines(content: str) -> str:
    """Blank out pure-comment lines so prose like 'never use eval()' in a
    comment does not fire code-execution rules (audit good-03 FP)."""
    return "\n".join(
        "" if _COMMENT_LINE_RE.match(line) else line
        for line in (content or "").split("\n")
    )

# Heuristic: code that reads env vars.
ENV_USAGE_RE = re.compile(
    r"process\.env\.[A-Z_][A-Z0-9_]*|os\.environ\[|os\.environ\.get\(|os\.getenv\(|getenv\("
)

# Accept "owner/repo", "github.com/owner/repo", "https://github.com/owner/repo[.git]".
_REPO_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:github\.com[/:])?"
    r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9._-]{0,38}))"
    r"/"
    r"(?P<repo>[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99}?))"
    r"(?:\.git)?/?$"
)

_GH_HEADERS = {
    "User-Agent": "RepoGuard-WarRoom/1.0",
    "Accept": "application/vnd.github+json",
}

_GITHUB_TOKEN = (
    os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
    or os.environ.get("GITHUB_TOKEN")
    or os.environ.get("GH_TOKEN")
)

if _GITHUB_TOKEN:
    _GH_HEADERS["Authorization"] = f"Bearer {_GITHUB_TOKEN}"


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _redact(s: str) -> str:
    """Redact the middle of a secret-like string for safe display."""
    if len(s) <= 8:
        return "***REDACTED***"
    return s[:4] + "***REDACTED***" + s[-4:]


# ─── Input parsing ────────────────────────────────────────────────────────────

def normalize_repo(s: str):
    """Return (owner, repo, error_or_None).

    Accepted formats:
      owner/repo
      github.com/owner/repo
      https://github.com/owner/repo
      https://github.com/owner/repo.git
      Any of the above with trailing slash, query string, fragment,
      pasted whitespace/newlines, or URL suffixes like /tree/<branch>,
      /blob/<branch>/path, /pull/N, /issues/N, /actions, /wiki, etc.
    """
    s = (s or "").strip()          # strip all leading/trailing whitespace + newlines
    if not s:
        return None, None, "Repository is required."
    # Host-aware parsing (audit fix #5): never extract owner/repo from a
    # non-GitHub host and scan a same-named GitHub repo instead.
    lowered = s.lower()
    if "://" in lowered:
        host = lowered.split("://", 1)[1].split("/", 1)[0].split("@")[-1].split(":")[0]
        if host not in {"github.com", "www.github.com"}:
            return None, None, (
                f"HOST_MISMATCH: '{host}' is not github.com. This input is not scanned "
                "against GitHub; resubmit with the matching provider or as a generic "
                "git URL / archive so the repository you named is the one scanned."
            )
    elif lowered.startswith(("git@", "ssh://")) or "@" in s.split("/", 1)[0]:
        host_part = s.split("@", 1)[-1].split(":", 1)[0].split("/", 1)[0].lower()
        if host_part not in {"github.com", "www.github.com"}:
            return None, None, (
                f"HOST_MISMATCH: '{host_part}' is not github.com. Resubmit with the "
                "matching provider or as a generic git URL / archive."
            )
    elif s.startswith(("/", "./", "../", "~")) or ("/" in s and "." in s.split("/", 1)[0]):
        return None, None, (
            "HOST_MISMATCH: this looks like a local path or non-GitHub host, not a "
            "GitHub owner/repo. Resubmit as an archive upload or a generic git URL."
        )
    # Strip query strings / fragments / trailing slashes
    s = s.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    # Strip GitHub URL suffixes after owner/repo:
    # /tree/<branch>[/path], /blob/<branch>/path, /pull/N, /issues/N, /actions, etc.
    s = re.sub(r"/(tree|blob|pull|issues|actions|wiki|releases|commits?|compare)(/.*)?$", "", s)
    m = _REPO_RE.search(s)
    if not m:
        return None, None, (
            "Couldn't parse that as a GitHub repo. "
            "Use owner/repo or a full GitHub URL like https://github.com/owner/repo"
        )
    return m.group("owner"), m.group("repo"), None


# ─── GitHub fetching (unauthenticated, public repos only) ────────────────────

class GitHubRateLimited(Exception):
    """Raised when GitHub returns 403/429 mid-scan so the caller can fail fast."""
    pass


def _gh_headers_for(token: str | None = None) -> dict:
    headers = dict(_GH_HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _gh_get(url: str, token: str | None = None):
    return requests.get(url, headers=_gh_headers_for(token), timeout=TIMEOUT)


def _is_rate_limited(r) -> bool:
    if r.status_code == 429:
        return True
    if r.status_code == 403:
        body_lower = (getattr(r, "text", "") or "").lower()
        if "rate limit" in body_lower or "api rate limit" in body_lower:
            return True
        if r.headers.get("X-RateLimit-Remaining") == "0":
            return True
    return False


def _fetch_file(owner: str, repo: str, path: str, ref: str, token: str | None = None):
    try:
        r = _gh_get(f"{GITHUB_API}/repos/{owner}/{repo}/contents/{path}?ref={ref}", token=token)
    except requests.RequestException:
        return None
    if _is_rate_limited(r):
        raise GitHubRateLimited()
    if r.status_code == 404:
        return None  # legitimate "file does not exist" — not a fetch failure
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("encoding") != "base64":
        return None
    raw = data.get("content") or ""
    if not raw:
        return None  # >1MB files come back without inline content
    try:
        return base64.b64decode(raw).decode("utf-8", errors="replace")
    except Exception:
        return None


def _safe_fetch(owner: str, repo: str, path: str, ref: str, token: str | None = None):
    """Thread-safe wrapper used by the parallel fan-out.

    Returns:
      - the file's text content on success
      - None if the file is missing or the fetch failed in a non-rate-limit way
      - the string "RATE_LIMIT" sentinel if GitHub returned a rate-limit
        signal (we can't raise across thread boundaries cleanly with
        executor.map, so the caller checks the sentinel)
    """
    try:
        return _fetch_file(owner, repo, path, ref, token=token)
    except GitHubRateLimited:
        return "RATE_LIMIT"


def _list_workflows(owner: str, repo: str, ref: str):
    try:
        r = _gh_get(f"{GITHUB_API}/repos/{owner}/{repo}/contents/.github/workflows?ref={ref}")
    except requests.RequestException:
        return []
    if _is_rate_limited(r):
        raise GitHubRateLimited()
    if r.status_code != 200:
        return []
    try:
        data = r.json()
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "file":
            continue
        name = item.get("name", "")
        if name.endswith((".yml", ".yaml")):
            out.append(item["path"])
    return out[:10]  # cap to keep scan time bounded


# ─── Finding builder ─────────────────────────────────────────────────────────

class _FindingBuilder:
    def __init__(self):
        self.findings = []
        self._seen = set()
        self._counter = 0

    def add(self, *, category, severity, file, title, what, why, how, fix_plan,
            evidence: dict | None = None):
        # De-dup identical findings.
        key = (category, file, title)
        if key in self._seen:
            return
        self._seen.add(key)
        self._counter += 1
        ev = evidence or {}
        self.findings.append({
            "id": f"f{self._counter}",
            "category": category,
            "severity": severity,
            "file": file,
            "status": "open",
            "shortExplanation": title,
            "whatBroke": what,
            "whyMatters": why,
            "howToFix": how,
            "fixPlan": fix_plan,
            # Evidence fields — present on every live-scan finding
            "ruleId":          ev.get("ruleId"),
            "evidenceType":    ev.get("evidenceType"),
            "evidenceFile":    ev.get("evidenceFile"),
            "evidenceSnippet": ev.get("evidenceSnippet"),
            "evidenceLine":    ev.get("evidenceLine"),
            "confidence":      ev.get("confidence"),
            "source":          ev.get("source", "live_github_scan"),
        })


# ─── Check engine ────────────────────────────────────────────────────────────

def _normalize_readme_key(file_map):
    for k in ("README.md", "readme.md", "Readme.md"):
        if k in file_map:
            return k, file_map[k]
    return None, None


def _normalize_env_example_key(file_map):
    for k in (".env.example", ".env.sample"):
        if k in file_map:
            return k, file_map[k]
    return None, None


def _run_checks(file_map: dict[str, str]):
    fb = _FindingBuilder()

    has_env_usage = any(ENV_USAGE_RE.search(c) for c in file_map.values())
    has_env_committed = ".env" in file_map
    env_example_path, env_example_content = _normalize_env_example_key(file_map)
    has_env_example = env_example_path is not None
    has_package_json = "package.json" in file_map
    has_lockfile = any(p in file_map for p in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock"))
    readme_path, readme_content = _normalize_readme_key(file_map)
    has_readme = readme_path is not None
    has_replit = ".replit" in file_map
    workflow_paths = [p for p in file_map if p.startswith(".github/workflows/")]

    pkg_scripts: dict = {}
    pkg_parse_failed = False
    if has_package_json:
        try:
            pkg = json.loads(file_map["package.json"])
            if isinstance(pkg, dict):
                scripts = pkg.get("scripts")
                if isinstance(scripts, dict):
                    pkg_scripts = scripts
        except Exception:
            pkg_parse_failed = True

    has_build = ("build" in pkg_scripts) if has_package_json else None
    has_start = (("start" in pkg_scripts) or ("dev" in pkg_scripts)) if has_package_json else None

    # ── Check 1: committed .env file ──
    if has_env_committed:
        fb.add(
            category="Secrets Exposure", severity="critical", file=".env",
            title=".env file committed to repository",
            what="A .env file is present and accessible at the repo's default branch.",
            why=("Anyone reading the repo (including bots that scrape public repos within minutes) can read every "
                 "environment value. Bots have been observed harvesting committed .env keys in under 5 minutes."),
            how="Remove .env from the repo, add it to .gitignore, rotate any secrets that were inside, and document expected variables in .env.example.",
            fix_plan=[
                "Add .env to .gitignore",
                "Run: git rm --cached .env",
                "Rotate every secret that was committed",
                "Re-create .env.example with placeholder values",
                "Commit and re-run the scan",
            ],
            evidence={
                "ruleId": "ENV_COMMITTED",
                "evidenceType": "file_presence",
                "evidenceFile": ".env",
                "evidenceSnippet": ".env found on the default branch — readable by anyone",
                "evidenceLine": None,
                "confidence": "high",
                "source": "live_github_scan",
            },
        )

    # ── Check 2: token-like values in any fetched file ──
    for path, content in file_map.items():
        for pat, label in SECRET_PATTERNS:
            m = pat.search(content)
            if m:
                redacted = _redact(m.group(0))
                fb.add(
                    category="Secrets Exposure", severity="critical", file=path,
                    title=f"{label} pattern detected in {path}",
                    what=f"A value matching the {label} pattern was found in {path}.",
                    why="Hardcoded credentials grant attackers immediate access to the upstream service. Anyone with read access to the repo gets the keys.",
                    how="Remove the literal value, store it in Replit Secrets, and replace with a runtime env lookup. Rotate the leaked credential at the provider.",
                    fix_plan=[
                        f"Locate and remove the value in {path}",
                        "Rotate the credential at the provider",
                        "Add the secret to Replit Secrets",
                        "Replace with a runtime env lookup",
                        "Re-run the scan to confirm",
                    ],
                    evidence={
                        "ruleId": "SECRET_PATTERN",
                        "evidenceType": "regex_match",
                        "evidenceFile": path,
                        "evidenceSnippet": redacted,
                        "evidenceLine": None,
                        "confidence": "high",
                        "source": "live_github_scan",
                    },
                )

    # ── Check 3: env usage but no .env.example ──
    if has_env_usage and not has_env_example and not has_env_committed:
        fb.add(
            category="Missing Environment Variable", severity="medium", file=".env.example",
            title="Code reads env vars but no .env.example exists",
            what="Code references process.env / os.environ / getenv but no .env.example documents which variables are required.",
            why="New contributors and the deploy environment will not know which variables to set, leading to silent crashes on startup.",
            how="Create .env.example listing every required variable with placeholder values.",
            fix_plan=[
                "List every env var the code reads",
                "Create .env.example with placeholder values",
                "Update README with a 'Required env vars' section",
                "Re-run the scan",
            ],
            evidence={
                "ruleId": "ENV_UNDOCUMENTED",
                "evidenceType": "code_pattern",
                "evidenceFile": ".env.example",
                "evidenceSnippet": "process.env / os.environ usage detected; .env.example absent",
                "evidenceLine": None,
                "confidence": "medium",
                "source": "live_github_scan",
            },
        )

    # ── Check 4: .env.example contains real-looking secrets ──
    if has_env_example and env_example_content:
        for pat, label in SECRET_PATTERNS:
            m = pat.search(env_example_content)
            if m:
                redacted = _redact(m.group(0))
                fb.add(
                    category="Secrets Exposure", severity="high", file=env_example_path,
                    title=f"{label} pattern in {env_example_path}",
                    what=f"{env_example_path} should hold placeholders only, but it contains a value matching the {label} pattern.",
                    why="If example values are treated as real secrets, real credentials get leaked to anyone who clones the repo.",
                    how="Replace the value with a clear placeholder like 'your-key-here' and rotate the credential if it was real.",
                    fix_plan=[
                        f"Replace the value with a placeholder in {env_example_path}",
                        "Rotate the credential at the provider if it was real",
                        "Re-run the scan",
                    ],
                    evidence={
                        "ruleId": "SECRET_IN_EXAMPLE",
                        "evidenceType": "regex_match",
                        "evidenceFile": env_example_path,
                        "evidenceSnippet": redacted,
                        "evidenceLine": None,
                        "confidence": "high",
                        "source": "live_github_scan",
                    },
                )
                break

    # ── Check 5/6: package.json scripts ──
    if has_package_json and not pkg_parse_failed:
        if not has_build:
            fb.add(
                category="Dependency Risk", severity="medium", file="package.json",
                title="No 'build' script in package.json",
                what="package.json defines no 'build' script.",
                why="Most deploy targets need a build step. Without one, the deploy will either skip the build or fail.",
                how="Add a 'build' script to package.json that produces the production output.",
                fix_plan=[
                    "Open package.json",
                    "Add scripts.build with the right command for your stack",
                    "Test it locally",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "MISSING_BUILD_SCRIPT",
                    "evidenceType": "config_missing_field",
                    "evidenceFile": "package.json",
                    "evidenceSnippet": 'scripts.build not present in package.json',
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )
        if not has_start:
            fb.add(
                category="Dependency Risk", severity="medium", file="package.json",
                title="No 'start' or 'dev' script in package.json",
                what="package.json defines neither a 'start' nor 'dev' script.",
                why="Replit Deployments and most hosts run `npm start`. Without it, the app cannot be launched.",
                how="Add a 'start' script (or 'dev' for the development workflow).",
                fix_plan=[
                    "Open package.json",
                    "Add scripts.start that runs the server",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "MISSING_START_SCRIPT",
                    "evidenceType": "config_missing_field",
                    "evidenceFile": "package.json",
                    "evidenceSnippet": 'scripts.start and scripts.dev both absent from package.json',
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )

    if has_package_json and not has_lockfile:
        fb.add(
            category="Dependency Risk", severity="low", file="package.json",
            title="No lockfile committed alongside package.json",
            what="package.json is present but no lockfile (pnpm-lock.yaml, package-lock.json, yarn.lock) is committed.",
            why="Without a lockfile, dependency versions can drift between developers and production, leading to non-reproducible builds.",
            how="Run your package manager's install command and commit the resulting lockfile.",
            fix_plan=[
                "Run your package manager (`pnpm install` / `npm install` / `yarn`)",
                "Commit the resulting lockfile",
                "Re-run the scan",
            ],
            evidence={
                "ruleId": "NO_LOCKFILE",
                "evidenceType": "file_presence",
                "evidenceFile": "package.json",
                "evidenceSnippet": "No pnpm-lock.yaml, package-lock.json, or yarn.lock found",
                "evidenceLine": None,
                "confidence": "high",
                "source": "live_github_scan",
            },
        )

    # ── Check 7-9: workflow files ──
    for wf in workflow_paths:
        wf_content = file_map[wf]
        if "permissions:" not in wf_content:
            fb.add(
                category="Permission Scope Risk", severity="high", file=wf,
                title="Workflow has no permissions block",
                what=f"{wf} has no `permissions:` block, so the GITHUB_TOKEN defaults to the repo-wide token scope.",
                why="An unscoped GITHUB_TOKEN gives any compromised step (malicious dep, supply-chain attack) full write access to the repo, including pushes to main.",
                how="Add an explicit `permissions:` block at workflow root, granting only the minimum scope each step needs.",
                fix_plan=[
                    "Add permissions: block at workflow root",
                    "Set contents: read for read-only jobs",
                    "Grant write scopes only where needed",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "WORKFLOW_NO_PERMISSIONS",
                    "evidenceType": "config_missing_field",
                    "evidenceFile": wf,
                    "evidenceSnippet": f"No 'permissions:' block found in {wf}",
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )
        if re.search(r"permissions:\s*write-all", wf_content):
            fb.add(
                category="Permission Scope Risk", severity="critical", file=wf,
                title="Workflow uses permissions: write-all",
                what=f"{wf} explicitly grants write-all on all token scopes.",
                why="Equivalent to handing a compromised dependency a master key. Any RCE in CI becomes a full repo takeover.",
                how="Replace `write-all` with the minimum specific scopes each job actually needs.",
                fix_plan=[
                    "Remove the `write-all` line",
                    "Add specific scopes per job (contents, pull-requests, etc.)",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "WORKFLOW_WRITE_ALL",
                    "evidenceType": "regex_match",
                    "evidenceFile": wf,
                    "evidenceSnippet": "permissions: write-all",
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )

    # ── Check 10: .replit deployment block ──
    if has_replit and "[deployment]" not in file_map[".replit"]:
        fb.add(
            category="Deployment Blocker", severity="high", file=".replit",
            title=".replit has no [deployment] block",
            what="The .replit file does not declare a [deployment] section, so Replit Deployments has no build or run command to execute.",
            why="Pressing Publish results in an immediate build error. The app cannot ship until this is corrected.",
            how="Add a [deployment] block with explicit build and run commands.",
            fix_plan=[
                "Open .replit",
                "Add [deployment] section",
                "Set build = your build command",
                "Set run = your start command",
                "Press Publish and confirm it succeeds",
            ],
            evidence={
                "ruleId": "REPLIT_NO_DEPLOYMENT",
                "evidenceType": "config_missing_field",
                "evidenceFile": ".replit",
                "evidenceSnippet": "[deployment] block absent from .replit",
                "evidenceLine": None,
                "confidence": "high",
                "source": "live_github_scan",
            },
        )

    # ── Check 11: unsafe execution patterns ──
    # Comment lines are blanked and test/fixture paths are suppressed so
    # prose and test doubles do not false-block clean repos (audit fix #3).
    for path, content in file_map.items():
        if _is_test_path(path):
            continue
        code_only = _strip_comment_lines(content)
        if _CHILD_PROCESS_IMPORT_RE.search(code_only) and _EXEC_INTERPOLATION_RE.search(code_only):
            fb.add(
                category="Unsafe Shell Execution", severity="high", file=path,
                title=f"Shell execution with string interpolation in {path}",
                what=f"{path} imports child_process and builds a shell command with concatenation/interpolation.",
                why="Interpolated shell commands turn any attacker-controlled value into arbitrary command execution.",
                how="Use execFile/spawn with an argument array and validated inputs; never build shell strings from variables.",
                fix_plan=[
                    f"Find the interpolated exec/spawn call in {path}",
                    "Replace with execFile + argument array",
                    "Add a regression test that rejects malicious input",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "UNSAFE_EXEC_INTERPOLATION",
                    "evidenceType": "regex_match_multiline",
                    "evidenceFile": path,
                    "evidenceSnippet": "child_process + interpolated exec/spawn",
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )
        for pat, label, sev in UNSAFE_PATTERNS:
            m = pat.search(code_only)
            if m:
                redacted = _redact(m.group(0))
                fb.add(
                    category="Unsafe Shell Execution", severity=sev, file=path,
                    title=f"Use of {label} detected in {path}",
                    what=f"{path} contains a use of `{label}`, a known-dangerous pattern.",
                    why="If the input is ever attacker-controlled, this becomes arbitrary code or shell execution. Even when 'safe today', it is brittle to future regressions.",
                    how=f"Replace `{label}` with a safer alternative — strict input validation, an allowlist, or a non-shell API.",
                    fix_plan=[
                        f"Find the use of {label} in {path}",
                        "Replace with a safer alternative",
                        "Add a regression test that rejects malicious input",
                        "Re-run the scan",
                    ],
                    evidence={
                        "ruleId": "UNSAFE_EXEC",
                        "evidenceType": "regex_match",
                        "evidenceFile": path,
                        "evidenceSnippet": redacted,
                        "evidenceLine": None,
                        "confidence": "medium",
                        "source": "live_github_scan",
                    },
                )

    # ── Check 12: README presence + content ──
    if not has_readme:
        fb.add(
            category="Documentation Readiness", severity="low", file="README.md",
            title="No README.md found",
            what="The repository has no README.md file.",
            why="Visitors, contributors, and even your future self will not know what the project does, how to install it, or how to run it.",
            how="Create a README.md with at least: project description, install steps, run command, deploy notes.",
            fix_plan=[
                "Create README.md",
                "Add: 'About' / 'Install' / 'Run' / 'Deploy' sections",
                "Re-run the scan",
            ],
            evidence={
                "ruleId": "README_MISSING",
                "evidenceType": "file_presence",
                "evidenceFile": "README.md",
                "evidenceSnippet": "README.md not found on default branch",
                "evidenceLine": None,
                "confidence": "high",
                "source": "live_github_scan",
            },
        )
    elif readme_content:
        readme_lower = readme_content.lower()
        missing = []
        if not re.search(r"\b(install|setup|getting started)\b", readme_lower):
            missing.append("install/setup")
        if not re.search(r"\b(run|usage|start)\b", readme_lower):
            missing.append("run/usage")
        if missing:
            fb.add(
                category="Documentation Readiness", severity="low", file=readme_path,
                title="README is missing key sections",
                what=f"{readme_path} exists but does not mention: {', '.join(missing)}.",
                why="Without these sections, new users cannot get the project running.",
                how="Add the missing sections to the README.",
                fix_plan=[
                    f"Add a section for: {', '.join(missing)}",
                    "Include the exact commands to install and run",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "README_INCOMPLETE",
                    "evidenceType": "content_check",
                    "evidenceFile": readme_path,
                    "evidenceSnippet": f"Missing sections: {', '.join(missing)}",
                    "evidenceLine": None,
                    "confidence": "medium",
                    "source": "live_github_scan",
                },
            )

    # ── Check 13: generic hardcoded credentials (audit fix #3) ──
    for path, content in file_map.items():
        if _is_test_path(path) or path in (".env", ".env.example", ".env.sample"):
            continue
        for m in GENERIC_SECRET_RE.finditer(_strip_comment_lines(content)):
            value = m.group(1)
            if _PLACEHOLDER_VALUE_RE.search(value):
                continue
            if any(pat.search(value) for pat, _ in SECRET_PATTERNS):
                continue  # already reported as a provider-token finding
            fb.add(
                category="Secrets Exposure", severity="critical", file=path,
                title=f"Hardcoded credential assignment in {path}",
                what=f"A credential-like variable is assigned a literal value in {path}.",
                why="Hardcoded credentials grant anyone with repo read access immediate use of the credential.",
                how="Move the value to a secret store / environment variable and rotate the exposed credential.",
                fix_plan=[
                    f"Remove the literal credential from {path}",
                    "Rotate the credential at the provider",
                    "Load it from the environment at runtime",
                    "Re-run the scan to confirm",
                ],
                evidence={
                    "ruleId": "SECRET_GENERIC",
                    "evidenceType": "regex_match",
                    "evidenceFile": path,
                    "evidenceSnippet": _redact(value),
                    "evidenceLine": None,
                    "confidence": "medium",
                    "source": "live_github_scan",
                },
            )
            break

    # ── Check 14: pull_request_target (GitHub-only, block-tier; audit #3) ──
    for wf in workflow_paths:
        wf_content = file_map[wf]
        if re.search(r"pull_request_target", wf_content):
            has_write_all = bool(re.search(r"permissions:\s*write-all", wf_content))
            checks_out_pr_head = bool(re.search(
                r"ref:\s*\$\{\{\s*github\.event\.pull_request\.head", wf_content))
            sev = "critical" if (has_write_all or checks_out_pr_head) else "high"
            fb.add(
                category="Permission Scope Risk", severity=sev, file=wf,
                title="Workflow uses pull_request_target trigger",
                what=f"{wf} runs on pull_request_target, which executes with base-repo secrets and write token scope.",
                why="Combined with checking out PR-head code or write-all permissions this is a known repository-takeover pattern.",
                how="Use pull_request for untrusted code, or never check out PR-head code under pull_request_target; scope permissions to read-only.",
                fix_plan=[
                    "Replace pull_request_target with pull_request where possible",
                    "Never check out github.event.pull_request.head under pull_request_target",
                    "Scope GITHUB_TOKEN permissions to the minimum",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "WORKFLOW_PULL_REQUEST_TARGET",
                    "evidenceType": "regex_match",
                    "evidenceFile": wf,
                    "evidenceSnippet": "pull_request_target",
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                    "scope": "github_only",
                },
            )

    # ── Check 15: TLS verification disabled (audit fix #3) ──
    for path, content in file_map.items():
        if _is_test_path(path):
            continue
        code_only = _strip_comment_lines(content)
        for pat, label in TLS_DISABLED_PATTERNS:
            if pat.search(code_only):
                fb.add(
                    category="Unsafe Shell Execution", severity="high", file=path,
                    title=f"TLS verification disabled in {path}",
                    what=f"{path} disables TLS certificate verification ({label}).",
                    why="Without certificate verification, network attackers can intercept and modify traffic (MITM).",
                    how="Remove the verification bypass and fix the underlying certificate issue instead.",
                    fix_plan=[
                        f"Remove '{label}' from {path}",
                        "Install the correct CA chain if a private CA is used",
                        "Re-run the scan",
                    ],
                    evidence={
                        "ruleId": "TLS_DISABLED",
                        "evidenceType": "regex_match",
                        "evidenceFile": path,
                        "evidenceSnippet": label,
                        "evidenceLine": None,
                        "confidence": "high",
                        "source": "live_github_scan",
                    },
                )
                break

    # ── Check 16: wildcard / floating dependency versions (JSON-parsed) ──
    if has_package_json and not pkg_parse_failed:
        try:
            pkg_obj = json.loads(file_map["package.json"])
        except Exception:
            pkg_obj = {}
        floating = []
        if isinstance(pkg_obj, dict):
            for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                deps = pkg_obj.get(section)
                if isinstance(deps, dict):
                    for name, spec in deps.items():
                        if isinstance(spec, str) and spec.strip() in {"*", "latest", "x", "X", ""}:
                            floating.append(name)
        if floating:
            fb.add(
                category="Dependency Risk", severity="medium", file="package.json",
                title="Wildcard dependency version in package.json",
                what=f"Dependencies with floating versions: {', '.join(sorted(floating)[:8])}.",
                why="Floating versions let a compromised or breaking upstream release enter builds without review.",
                how="Pin exact versions (or tight ranges) and commit the lockfile.",
                fix_plan=[
                    "Pin each floating dependency to a reviewed version",
                    "Regenerate and commit the lockfile",
                    "Re-run the scan",
                ],
                evidence={
                    "ruleId": "DEP_WILDCARD",
                    "evidenceType": "config_check",
                    "evidenceFile": "package.json",
                    "evidenceSnippet": f"floating: {', '.join(sorted(floating)[:8])}",
                    "evidenceLine": None,
                    "confidence": "high",
                    "source": "live_github_scan",
                },
            )

    # ── Check 17: non-GitHub CI danger patterns (provider CI files) ──
    _CI_FILES = {
        ".gitlab-ci.yml": "GitLab CI", ".gitlab-ci.yaml": "GitLab CI",
        "bitbucket-pipelines.yml": "Bitbucket Pipelines",
        "azure-pipelines.yml": "Azure Pipelines", "azure-pipelines.yaml": "Azure Pipelines",
        ".circleci/config.yml": "CircleCI", "Jenkinsfile": "Jenkins",
    }
    for path, content in file_map.items():
        ci_name = _CI_FILES.get(path)
        if not ci_name:
            continue
        if re.search(r"(?i)\b(?:echo|printenv|env)\b[^\n]*\$(?:\{)?[A-Z_]*(?:TOKEN|SECRET|PASSWORD|KEY)", content):
            fb.add(
                category="Secrets Exposure", severity="high", file=path,
                title=f"{ci_name} may print secrets to build logs",
                what=f"{path} appears to echo a secret-bearing variable.",
                why="CI logs are widely visible; printed secrets are harvested by bots.",
                how="Remove secret echoing; mask variables and pass secrets via the CI secret store only.",
                fix_plan=[f"Remove the secret-printing line from {path}", "Rotate any exposed secret", "Re-run the scan"],
                evidence={
                    "ruleId": "CI_SECRET_ECHO", "evidenceType": "regex_match",
                    "evidenceFile": path, "evidenceSnippet": "secret variable echoed in CI",
                    "evidenceLine": None, "confidence": "medium", "source": "live_github_scan",
                },
            )

    # ── Check: script-bearing SVG (SVG is text; it is scanned as text) ──
    for path, content in file_map.items():
        if path.lower().endswith(".svg") and re.search(
                r"<script|\son\w+\s*=|javascript:", content, re.IGNORECASE):
            fb.add(
                category="Unsafe Shell Execution", severity="high", file=path,
                title=f"Script-bearing SVG in {path}",
                what="An SVG file contains script, an event handler, or a javascript: URI.",
                why="SVG script executes in the viewer's browser when the image is opened directly.",
                how="Remove script/handlers from the SVG or serve it with a restrictive Content-Security-Policy.",
                fix_plan=[f"Strip script and event handlers from {path}", "Re-run the scan"],
                evidence={
                    "ruleId": "SVG_SCRIPT", "evidenceType": "pattern_match",
                    "evidenceFile": path, "evidenceSnippet": "script content in SVG",
                    "evidenceLine": None, "confidence": "high", "source": "live_github_scan",
                },
            )

    signals = {
        "has_env_committed": has_env_committed,
        "has_env_example": has_env_example,
        "has_env_usage": has_env_usage,
        "has_package_json": has_package_json,
        "has_build": has_build,
        "has_start": has_start,
        "has_workflows": bool(workflow_paths),
        "has_readme": has_readme,
        "has_replit": has_replit,
        "has_replit_deployment": has_replit and "[deployment]" in file_map.get(".replit", ""),
    }
    return fb.findings, signals


# ─── Score, status, gates ────────────────────────────────────────────────────

def _calc_score(findings):
    score = 100
    for f in findings:
        score -= SEVERITY_WEIGHTS.get(f["severity"], 0)
    return max(0, score)


def _derive_status(score, findings):
    has_critical = any(f["severity"] == "critical" for f in findings)
    has_high = any(f["severity"] == "high" for f in findings)
    if has_critical or score < 60:
        return "SHIP_BLOCKED"
    if has_high or score < 85:
        return "NEEDS_REVIEW"
    return "SAFE_TO_SHIP"


def coverage_is_complete(coverage: Any) -> bool:
    """True only when the scan can show that it read the whole repository.

    Fails closed: missing, malformed, truncated, failed or short coverage is
    incomplete. Callers must never treat "not reported" as "fully covered".
    """
    if not isinstance(coverage, dict):
        return False
    try:
        examined = int(coverage["files_examined"])
        total = int(coverage["files_total"])
        failed = int(coverage.get("fetch_failed") or 0)
    except (KeyError, TypeError, ValueError):
        return False
    if examined <= 0 or failed or coverage.get("truncated"):
        return False
    # Executable / unknown / payload-carrying binaries were not examined
    # and cannot be waved through (Spec 3). Known binaries are listed in
    # binary_files and are outside the text denominator.
    for key in ("executable_binaries", "unknown_binaries", "embedded_payload_files"):
        if coverage.get(key):
            return False
    if coverage.get("text_total") is not None:
        try:
            return examined >= int(coverage["text_total"])
        except (TypeError, ValueError):
            return False
    # Legacy coverage (pre-Spec-3, no classification): binaries counted
    # against coverage, so a shortfall stays inconclusive.
    return examined >= total


def describe_inconclusive(status: str, coverage: Any) -> str | None:
    """Plain-language reason for an INCONCLUSIVE verdict, else None."""
    if status != "INCONCLUSIVE":
        return None
    if not isinstance(coverage, dict) or coverage.get("coverage_reported") is False:
        return (
            "The source did not report how much of the repository was examined; "
            "absence of findings is not proof of safety."
        )
    for key, label in (("executable_binaries", "executable binary file(s) present and not code-scanned"),
                       ("unknown_binaries", "unrecognized binary file(s) present and not code-scanned"),
                       ("embedded_payload_files", "image file(s) with data appended after the image end marker")):
        files = coverage.get(key) or []
        if files:
            return (f"{len(files)} {label}: {', '.join(files[:5])}; "
                    "absence of findings is not proof of safety.")
    denominator = coverage.get("text_total", coverage.get("files_total"))
    return (
        f"Partial examination: {coverage.get('files_examined')} of "
        f"{denominator} text files examined within scan caps; "
        "absence of findings is not proof of safety."
    )


def is_retryable_partial(result: Any) -> bool:
    """True when files failed to download, so a rescan may see more.

    Such a result must not be cached against the commit: a passing network
    fault would otherwise be served as the answer until the entry expires.
    Size-cap truncation is deterministic and stays cacheable.
    """
    coverage = result.get("coverage") if isinstance(result, dict) else None
    try:
        return int((coverage or {}).get("fetch_failed") or 0) > 0
    except (AttributeError, TypeError, ValueError):
        return True


def derive_status_with_coverage(score, findings, coverage: dict | None):
    """Coverage-honest verdict (audit fix #2).

    A SAFE verdict is only honest when the examination actually covered the
    repository. Blocking evidence stays blocking (it is real), but a clean
    result over an empty or truncated examination is INCONCLUSIVE — never
    SAFE. `coverage` = {files_examined, files_total, truncated}.
    Missing or malformed coverage is treated as incomplete, not as complete.
    """
    status = _derive_status(score, findings)
    if status == "SHIP_BLOCKED":
        return status
    if isinstance(coverage, dict) and not coverage.get("files_examined"):
        return "INCONCLUSIVE"
    if not coverage_is_complete(coverage):
        # Partial examination: findings found are real, absence is not proof.
        return "INCONCLUSIVE" if status == "SAFE_TO_SHIP" else status
    return status


# Gates whose "pass" means "nothing bad was seen". That claim needs a complete
# examination. The other gates pass on something that was actually found.
_ABSENCE_GATES = {"g1", "g5", "g6"}


def derive_gates_with_coverage(signals, findings, coverage: dict | None):
    """Checklist that never shows an unproven "nothing found" as a pass."""
    gates = _derive_gates(signals, findings)
    if coverage_is_complete(coverage):
        return gates
    absence = set(_ABSENCE_GATES)
    if not signals.get("has_env_usage"):
        absence.add("g2")  # "No env var usage detected" is also an absence claim
    seen = coverage if isinstance(coverage, dict) else {}
    if seen.get("coverage_reported", True) and seen.get("files_total"):
        detail = (f"Not proven: {seen.get('files_examined') or 0} of "
                  f"{seen.get('text_total', seen['files_total'])} files examined")
    else:
        detail = "Not proven: scan coverage was not reported"
    for gate in gates:
        if gate["id"] in absence and gate["state"] == "pass":
            gate["state"] = "warning"
            gate["detail"] = detail
    return gates


def _derive_gates(signals, findings):
    has_secrets = any(f["category"] == "Secrets Exposure" for f in findings)
    has_env_finding = any(f["category"] == "Missing Environment Variable" for f in findings)
    has_workflow_perm = any(f["category"] == "Permission Scope Risk" for f in findings)
    has_unsafe = any(f["category"] == "Unsafe Shell Execution" for f in findings)
    has_critical_unsafe = any(
        f["category"] == "Unsafe Shell Execution" and f["severity"] == "critical"
        for f in findings
    )
    has_doc_finding = any(f["category"] == "Documentation Readiness" for f in findings)
    has_replit_dep_finding = any(f["category"] == "Deployment Blocker" for f in findings)

    secrets_count = sum(1 for f in findings if f["category"] == "Secrets Exposure")

    gates = []
    gates.append({
        "id": "g1", "label": "No exposed secrets",
        "state": "fail" if has_secrets else "pass",
        "detail": f"{secrets_count} finding(s)" if has_secrets else "Scanner found no leaked credentials",
    })

    if signals["has_env_usage"]:
        gates.append({
            "id": "g2", "label": "Environment variables documented",
            "state": "fail" if has_env_finding else "pass",
            "detail": "Missing .env.example" if has_env_finding else ".env.example present",
        })
    else:
        gates.append({
            "id": "g2", "label": "Environment variables documented",
            "state": "pass", "detail": "No env var usage detected",
        })

    if signals["has_package_json"]:
        gates.append({
            "id": "g3", "label": "Build command detected",
            "state": "pass" if signals["has_build"] else "fail",
            "detail": "scripts.build present" if signals["has_build"] else "No 'build' script",
        })
        gates.append({
            "id": "g4", "label": "Start command detected",
            "state": "pass" if signals["has_start"] else "fail",
            "detail": "scripts.start/dev present" if signals["has_start"] else "No 'start' or 'dev' script",
        })
    else:
        gates.append({"id": "g3", "label": "Build command detected", "state": "warning",
                      "detail": "No package.json found — not a Node project"})
        gates.append({"id": "g4", "label": "Start command detected", "state": "warning",
                      "detail": "No package.json found — not a Node project"})

    if signals["has_workflows"]:
        gates.append({
            "id": "g5", "label": "Workflow files validated",
            "state": "fail" if has_workflow_perm else "pass",
            "detail": "Permission scope risk detected" if has_workflow_perm else "Workflow permissions look scoped",
        })
    else:
        gates.append({"id": "g5", "label": "Workflow files validated", "state": "pass",
                      "detail": "No workflow files found"})

    gates.append({
        "id": "g6", "label": "No critical unsafe execution patterns",
        "state": "fail" if has_critical_unsafe else ("warning" if has_unsafe else "pass"),
        "detail": "Critical unsafe pattern detected" if has_critical_unsafe
                  else ("Non-critical unsafe pattern detected" if has_unsafe else "Clean"),
    })

    gates.append({
        "id": "g7", "label": "README/setup instructions present",
        "state": "fail" if has_doc_finding else "pass",
        "detail": "Documentation finding open" if has_doc_finding else "README documents setup",
    })

    if signals["has_replit_deployment"]:
        gates.append({"id": "g8", "label": "Replit deployment path identifiable",
                      "state": "pass", "detail": "[deployment] block present"})
    elif has_replit_dep_finding:
        gates.append({"id": "g8", "label": "Replit deployment path identifiable",
                      "state": "fail", "detail": "[deployment] block missing"})
    else:
        gates.append({"id": "g8", "label": "Replit deployment path identifiable",
                      "state": "warning", "detail": "No .replit file found"})

    return gates


# ─── Public API ──────────────────────────────────────────────────────────────

# Full-tree examination caps (audit fix #2). The scan examines every text
# file in the tree within these bounds and reports coverage honestly;
# anything beyond the caps makes the verdict INCONCLUSIVE, never SAFE.
MAX_TREE_FILES = 1500
MAX_FILE_BYTES = 512_000
MAX_TOTAL_BYTES = 25_000_000
_BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf", ".zip", ".gz",
    ".tar", ".jar", ".class", ".so", ".dll", ".exe", ".bin", ".woff", ".woff2",
    ".ttf", ".otf", ".mp3", ".mp4", ".mov", ".pyc", ".o", ".a", ".dylib",
    ".db", ".sqlite", ".sqlite3", ".parquet", ".npy", ".npz",
}


def _looks_binary(path: str, size: int | None = None) -> bool:
    return classify_by_extension(path) != TEXT


def _fetch_tree(owner: str, repo: str, ref: str, token: str | None = None):
    """Return (paths_with_sizes, truncated_by_github) via the git trees API."""
    r = _gh_get(f"{GITHUB_API}/repos/{owner}/{repo}/git/trees/{ref}?recursive=1", token=token)
    if _is_rate_limited(r):
        raise GitHubRateLimited()
    if r.status_code != 200:
        return None, False
    try:
        data = r.json()
    except ValueError:
        return None, False
    entries = []
    for item in data.get("tree") or []:
        if item.get("type") == "blob":
            entries.append((item.get("path", ""), item.get("size") or 0))
    return entries, bool(data.get("truncated"))


def _fetch_head(owner: str, repo: str, branch: str, token: str | None = None):
    """Best-effort HEAD commit identity for provenance (sha, timestamp)."""
    try:
        r = _gh_get(f"{GITHUB_API}/repos/{owner}/{repo}/branches/{branch}", token=token)
    except requests.RequestException:
        return None, None
    if r.status_code != 200:
        return None, None
    try:
        data = r.json()
    except ValueError:
        return None, None
    commit = data.get("commit") or {}
    sha = commit.get("sha")
    timestamp = ((commit.get("commit") or {}).get("committer") or {}).get("date")
    return sha, timestamp


MAX_TARBALL_BYTES = 40_000_000        # compressed download cap
MAX_TARBALL_MEMBERS = 20_000


def _priority_key(path: str) -> int:
    if path in CORE_FILES or path.startswith(".github/workflows/"):
        return 0
    if "/" not in path:
        return 1
    return 2


def _fetch_via_tarball(owner: str, repo: str, branch: str, token: str | None = None):
    """Whole-tree fetch in one API request via the tarball endpoint.

    Returns (file_map, files_seen, coverage), or None when the
    tarball path is unavailable (caller falls back to tree+contents).
    Raises GitHubRateLimited on a rate-limit response.
    """
    import io
    import tarfile

    try:
        r = requests.get(
            f"{GITHUB_API}/repos/{owner}/{repo}/tarball/{branch}",
            headers=_gh_headers_for(token), timeout=(8, 60), stream=True)
    except requests.RequestException:
        return None
    if _is_rate_limited(r):
        raise GitHubRateLimited()
    if r.status_code != 200:
        return None
    raw = bytearray()
    try:
        for chunk in r.iter_content(chunk_size=1 << 16):
            raw.extend(chunk)
            if len(raw) > MAX_TARBALL_BYTES:
                return None  # oversize: tree+contents path caps honestly
    except requests.RequestException:
        return None

    coverage = new_coverage()
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(raw)), mode="r:gz") as tf:
            members = [m for m in tf.getmembers() if m.isfile()]
            if len(members) > MAX_TARBALL_MEMBERS:
                coverage["truncated"] = True
                members = members[:MAX_TARBALL_MEMBERS]
            # GitHub tarballs wrap everything in one top-level dir.
            entries: list[tuple[str, Any]] = []
            for m in members:
                path = m.name.split("/", 1)[1] if "/" in m.name else m.name
                if not path or path.startswith("/") or ".." in path.split("/"):
                    continue
                entries.append((path, m))
            coverage["files_total"] = len(entries)
            entries.sort(key=lambda e: _priority_key(e[0]))
            file_map: dict[str, str] = {}
            files_seen: list[str] = []
            total_bytes = 0
            for path, member in entries:
                ext_class = classify_by_extension(path)
                if member.size > MAX_FILE_BYTES:
                    if ext_class == BINARY_KNOWN:
                        record_binary(coverage, path, BINARY_KNOWN)  # listed, not scanned
                    elif ext_class != TEXT:
                        record_binary(coverage, path, ext_class)
                    else:
                        coverage["text_total"] += 1
                        coverage["skipped_oversize"] += 1
                        coverage["truncated"] = True
                    continue
                if len(file_map) >= MAX_TREE_FILES or total_bytes + member.size > MAX_TOTAL_BYTES:
                    if ext_class == TEXT:
                        coverage["text_total"] += 1
                    coverage["truncated"] = True
                    continue
                extracted = tf.extractfile(member)
                data = extracted.read() if extracted else b""
                # Magic bytes decide, not the filename: text in a .png is
                # scanned as text; an executable renamed .png is not.
                classification, mismatch = classify_content(path, data)
                if mismatch:
                    coverage["extension_mismatches"].append(path)
                if classification != TEXT:
                    record_binary(coverage, path, classification)
                    continue
                coverage["text_total"] += 1
                file_map[path] = data.decode("utf-8", errors="replace")
                files_seen.append(path)
                total_bytes += len(data)
            coverage["files_examined"] = len(files_seen)
            return file_map, files_seen, coverage
    except (tarfile.TarError, EOFError, OSError):
        return None


def _fetch_via_tree_api(owner: str, repo: str, branch: str, token: str | None = None):
    """Fallback: recursive tree listing + per-file Contents fetches.

    Full-tree examination (audit fix #2) within explicit caps;
    core/config/CI files fetched first so a truncated examination
    still sees the highest-signal paths. Raises GitHubRateLimited.
    """
    coverage = new_coverage()
    tree_entries, tree_truncated = _fetch_tree(owner, repo, branch, token=token)
    if tree_entries is None:
        # Tree API unavailable: fall back to core+workflow paths, marked
        # truncated so the verdict cannot claim SAFE on partial sight.
        tree_entries = [(p, 0) for p in CORE_FILES]
        tree_truncated = True
        tree_entries += [(p, 0) for p in _list_workflows(owner, repo, branch)]

    coverage["files_total"] = len(tree_entries)
    coverage["truncated"] = tree_truncated

    ordered = sorted(tree_entries, key=lambda e: _priority_key(e[0]))
    to_fetch: list[str] = []
    total_bytes = 0
    for path, size in ordered:
        # No content on this path, so extension classification only;
        # the tarball/clone paths sniff magic bytes. Known binaries are
        # listed outside the text denominator; executables block SAFE.
        ext_class = classify_by_extension(path)
        if ext_class != TEXT:
            record_binary(coverage, path, ext_class)
            continue
        coverage["text_total"] += 1
        if size and size > MAX_FILE_BYTES:
            coverage["skipped_oversize"] += 1
            coverage["truncated"] = True
            continue
        if len(to_fetch) >= MAX_TREE_FILES or total_bytes + (size or 0) > MAX_TOTAL_BYTES:
            coverage["truncated"] = True
            continue
        to_fetch.append(path)
        total_bytes += size or 0

    file_map: dict[str, str] = {}
    files_seen: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda p: (p, _safe_fetch(owner, repo, p, branch, token=token)),
            to_fetch,
        ))
    for path, outcome in results:
        if outcome == "RATE_LIMIT":
            raise GitHubRateLimited()
        if outcome is not None:
            if "\x00" in outcome[:4096]:
                # Text-named file with binary content: unknown binary,
                # and it leaves the text denominator only as a blocker.
                coverage["text_total"] -= 1
                record_binary(coverage, path, BINARY_UNKNOWN)
                continue
            file_map[path] = outcome  # type: ignore[assignment]
            files_seen.append(path)
        else:
            coverage["fetch_failed"] += 1
            coverage["truncated"] = True
    coverage["files_examined"] = len(files_seen)
    return file_map, files_seen, coverage


def scan_repo(repo_input: str, token: str | None = None) -> dict[str, Any]:
    owner, repo, err = normalize_repo(repo_input)
    if err:
        code = "HOST_MISMATCH" if err.startswith("HOST_MISMATCH") else "INVALID_INPUT"
        return {"ok": False, "error": code, "message": err}

    # Token read at call time (not only import time) so a container
    # GITHUB_TOKEN/GH_TOKEN always lifts the API rung off the shared
    # unauthenticated 60/hr quota (Dec 18 F4: express/lodash died on
    # that quota after the clone rung timed out).
    effective_token = (
        token
        or os.environ.get("GITHUB_PERSONAL_ACCESS_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or _GITHUB_TOKEN
    )
    try:
        meta_r = _gh_get(f"{GITHUB_API}/repos/{owner}/{repo}", token=effective_token)
    except requests.RequestException:
        return {"ok": False, "error": "NETWORK_ERROR",
                "message": "Could not reach GitHub. Try again or use the sample scan."}

    if meta_r.status_code == 404:
        return {
            "ok": False,
            "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
            "message": (
                f"RepoGuard can scan public repos without login. "
                f"'{owner}/{repo}' appears to be private, inaccessible, or does not exist. "
                f"Check the repo name and make sure it's public."
            ),
        }
    if meta_r.status_code == 403:
        if _is_rate_limited(meta_r):
            return {"ok": False, "error": "RATE_LIMIT",
                    "message": "GitHub API rate limit reached. Wait a minute or use the sample scan."}
        return {
            "ok": False,
            "error": "REPO_NOT_PUBLIC_OR_INACCESSIBLE",
            "message": (
                "RepoGuard can scan public repos without login. "
                "This repo appears private, inaccessible, or requires authentication."
            ),
        }
    if meta_r.status_code == 451:
        return {"ok": False, "error": "BLOCKED",
                "message": "Repository is blocked or unavailable."}
    if meta_r.status_code != 200:
        return {"ok": False, "error": "GITHUB_ERROR",
                "message": f"GitHub returned HTTP {meta_r.status_code}"}

    try:
        meta = meta_r.json()
    except ValueError:
        return {"ok": False, "error": "GITHUB_ERROR", "message": "GitHub response was not JSON."}

    if meta.get("private") and not effective_token:
        return {
            "ok": False,
            "error": "REPOSITORY_ACCESS_REQUIRED",
            "message": (
                "This repository is private. RepoGuard can scan it as soon as access "
                "is granted by any rung: resubmit with a per-request GitHub token "
                "(fine-grained, read-only, this repo only), a GitHub App installation "
                "token, a generic HTTPS git URL the token can clone, or a zip/tarball "
                "archive of the repository."
            ),
            "unlock": [
                "per-request GitHub token (read-only, single-repo scope preferred)",
                "GitHub App installation token for an app installed on this repo",
                "zip/tarball archive upload of the repository contents",
            ],
        }

    default_branch = meta.get("default_branch") or "main"
    head_sha, head_timestamp = _fetch_head(owner, repo, default_branch, token=effective_token)

    # Quota honesty: if GitHub already reports an exhausted quota,
    # say so instead of burning the scan into a partial failure.
    if str(meta_r.headers.get("X-RateLimit-Remaining", "")).strip() == "0":
        return {
            "ok": False, "error": "RATE_LIMIT",
            "message": (
                "GitHub API rate limit is exhausted for this service. "
                "Retry after the quota resets, or resubmit with a "
                "per-request GitHub token / archive upload."
            ),
        }

    file_map: dict[str, str] = {}
    files_seen: list[str] = []
    coverage = new_coverage()

    # Batched fetch first (Dec 18 F4): the tarball endpoint returns
    # the whole tree in ONE API request, where the Contents API
    # costs one request per file and dies on the unauthenticated
    # 60/hr quota for any mid-size repo. The tree+contents path
    # remains as fallback when the tarball is unavailable/oversize.
    try:
        tarball_result = _fetch_via_tarball(owner, repo, default_branch, token=effective_token)
        if tarball_result is not None:
            file_map, files_seen, coverage = tarball_result
        else:
            file_map, files_seen, coverage = _fetch_via_tree_api(
                owner, repo, default_branch, token=effective_token)
    except GitHubRateLimited:
        return {
            "ok": False,
            "error": "RATE_LIMIT",
            "message": (
                "GitHub API rate limit reached partway through the scan. "
                "Wait a minute and try again, or resubmit with a "
                "per-request GitHub token / archive upload."
            ),
        }

    if coverage["files_examined"] == 0:
        # Zero examined files is not a verdict (rail contract: an
        # ok:true result must never carry files_examined=0 — the
        # Dec 18 canonical-shape defect sold exactly that). Report
        # an honest failure: retryable when fetches failed, a plain
        # no-examinable-files outcome for empty/binary-only repos.
        retryable = coverage.get("fetch_failed", 0) > 0
        return {
            "ok": False,
            "error": "NO_EXAMINABLE_FILES",
            "message": (
                "RepoGuard reached the repository but could not examine "
                "any file in it (empty repository, binary/oversize-only "
                "contents, or fetch failures). No verdict is claimed."
            ),
            "coverage": coverage,
            "retryable": retryable,
        }

    findings, signals = _run_checks(file_map)
    score = _calc_score(findings)
    status = derive_status_with_coverage(score, findings, coverage)
    gates = derive_gates_with_coverage(signals, findings, coverage)

    files_unavailable = max(0, int(coverage.get("text_total") or 0) - len(files_seen))

    return {
        "ok": True,
        "provider": "github",
        "repo": {
            "provider": "github",
            "owner": owner,
            "name": repo,
            "fullName": f"{owner}/{repo}",
            "url": f"https://github.com/{owner}/{repo}",
            "defaultBranch": default_branch,
            "stars": meta.get("stargazers_count"),
            "language": meta.get("language"),
            "description": meta.get("description"),
        },
        "commitSha": head_sha,
        "commitTimestamp": head_timestamp,
        "scanTime": datetime.now(timezone.utc).isoformat(),
        "filesScanned": files_seen,
        "filesUnavailable": files_unavailable,
        "coverage": coverage,
        "visibility": "private" if meta.get("private") else "public",
        "rulesExecuted": RULES_EXECUTED,
        "findings": findings,
        "score": score,
        "scoreProjected": min(100, score + sum(
            SEVERITY_WEIGHTS.get(f["severity"], 0) for f in findings
        )),
        "status": status,
        "inconclusive_reason": describe_inconclusive(status, coverage),
        "coverage_note": coverage_note(coverage),
        "gates": gates,
    }
