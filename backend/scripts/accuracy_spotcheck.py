#!/usr/bin/env python3
"""RepoGuard accuracy spot-check across sources (Track 2, Dec 17 2026).

Runs the reputation audit's 11 seeded fixtures (20 ground-truth instances;
the lodash CVE instance is a capability probe excluded from denominators
until Melvin rules on CVE scope, audit fix #8) through every source rung:

  inline_files     buyer-supplied file contents
  archive_zip      zip upload (universal fallback)
  archive_tar_gz   tarball upload
  github_url_clone https://github.com/... clone rung
  gitlab_url_clone https://gitlab.com/... clone rung (non-GitHub source)
  generic_url_clone https://git.example.test/... generic HTTPS git rung

Clone rungs run against local bare git repositories built from the same
fixture trees: DNS/transport is stubbed at the git-exec boundary (the SSRF
destination-IP layer is unit-tested separately in
tests/test_source_resolution.py and tests/test_source_adapters.py), while
clone collection (ls-tree/show, caps, coverage) and the full check suite
run for real. Live public-GitHub accuracy is evidenced separately by the
x402 acceptance probe and the rail proof (octocat/Hello-World).

Prints one JSON document: per-source and per-finding-type precision/recall,
false-SAFE / false-block counts, coverage, wrong-host and private-unlock
outcomes, and the CVE probe result. Exit code is non-zero if any source
misses the external-sales bar (recall >= 0.90, zero false-SAFEs, zero
false-blocks).
"""
import base64
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import source_adapters  # noqa: E402
from source_resolution import resolve_and_scan  # noqa: E402

FIXTURES = BACKEND / "tests" / "fixtures"
GT = json.loads((FIXTURES / "ground-truth.json").read_text())
INSTANCES = [i for i in GT["instances"] if i["type"] != "vuln-dep-probe"]

# Mirrors tests/test_fixture_gate.py RULE_MAP (engine ruleId -> audit type).
RULE_MAP = {
    "ENV_COMMITTED": "env-committed",
    "SECRET_IN_EXAMPLE": "secret-in-example",
    "ENV_UNDOCUMENTED": "env-undocumented",
    "MISSING_BUILD_SCRIPT": "missing-build",
    "MISSING_START_SCRIPT": "missing-start",
    "NO_LOCKFILE": "dep-no-lockfile",
    "WORKFLOW_WRITE_ALL": "ci-write-all",
    "WORKFLOW_PULL_REQUEST_TARGET": "ci-prt",
    "WORKFLOW_NO_PERMISSIONS": "ci-no-permissions",
    "REPLIT_NO_DEPLOYMENT": "replit-no-deployment",
    "UNSAFE_EXEC": "unsafe-exec",
    "UNSAFE_EXEC_INTERPOLATION": "unsafe-exec",
    "README_MISSING": "readme",
    "README_INCOMPLETE": "readme",
    "SECRET_GENERIC": "secret-generic",
    "TLS_DISABLED": "tls-disabled",
    "DEP_WILDCARD": "dep-wildcard",
    "CI_SECRET_ECHO": "ci-secret-echo",
}


def hits(result):
    out = set()
    for f in result.get("findings") or []:
        rule = f.get("ruleId")
        if rule == "SECRET_PATTERN":
            title = f.get("shortExplanation", "")
            t = "secret-token-aws" if "AWS" in title else (
                "private-key" if "Private key" in title else "secret-token")
            out.add((t, f["file"]))
            continue
        t = RULE_MAP.get(rule)
        if t:
            out.add((t, f["file"]))
    return out


def fixture_files(name):
    root = FIXTURES / name
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append({"path": str(path.relative_to(root)),
                          "content": path.read_text(errors="replace")})
    return files


def zip_b64(name):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in fixture_files(name):
            zf.writestr(f"{name}/{f['path']}", f["content"])
    return base64.b64encode(buf.getvalue()).decode()


def tar_b64(name):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for f in fixture_files(name):
            data = f["content"].encode()
            info = tarfile.TarInfo(f"{name}/{f['path']}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode()


def make_bare_repos(tmp):
    """One local bare git repo per fixture; returns {fixture: bare_path}."""
    bares = {}
    env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "spotcheck", "GIT_AUTHOR_EMAIL": "spotcheck@example.test",
           "GIT_COMMITTER_NAME": "spotcheck", "GIT_COMMITTER_EMAIL": "spotcheck@example.test"}
    for name in GT["verdicts"]:
        work = Path(tmp) / f"{name}-work"
        bare = Path(tmp) / f"{name}.git"
        subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True, env=env)
        for f in fixture_files(name):
            dest = work / f["path"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(f["content"])
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "commit", "-qm", "fixture"], check=True, env=env)
        subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True, env=env)
        bares[name] = str(bare)
    return bares


def install_local_clone_transport(bares):
    """Stub DNS + clone transport to local bare repos (see module docstring)."""
    url_map = {}
    for name, bare in bares.items():
        url_map[f"https://github.com/fixture/{name}.git"] = bare
        url_map[f"https://gitlab.com/fixture/{name}.git"] = bare
        url_map[f"https://git.example.test/fixture/{name}.git"] = bare
    original_run_git = source_adapters._run_git

    def local_run_git(args, provider, timeout=20, cwd=None, text=True,
                      clone_url=None, credentials=None):
        if clone_url and args and args[0] == "clone":
            bare = url_map.get(clone_url)
            if not bare:
                return subprocess.CompletedProcess(
                    args, 128, stdout="" if text else b"",
                    stderr="fatal: repository not found" if text else b"fatal: repository not found")
            new_args = [bare if a == clone_url else a for a in args]
            env = {**os.environ, "GIT_ALLOW_PROTOCOL": "file:https",
                   "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
            return subprocess.run(
                ["git", "-c", "protocol.file.allow=always", *new_args],
                cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout, check=False, text=text)
        return original_run_git(args, provider, timeout=timeout, cwd=cwd,
                                text=text, clone_url=None, credentials=credentials)

    source_adapters._run_git = local_run_git
    source_adapters._validate_destination_ips = lambda host: None
    return url_map


def score_source(source, results):
    tp = fp = fn = 0
    per_type = {}
    false_safe = []
    false_block = []
    per_fixture = {}
    for name, gt_verdict in GT["verdicts"].items():
        result = results[name]
        gt_set = {(i["type"], i["file"]) for i in INSTANCES if i["fixture"] == name}
        got = hits(result) if result.get("ok") else set()
        tp += len(got & gt_set)
        fp += len(got - gt_set)
        fn += len(gt_set - got)
        for t, _file in gt_set | got:
            row = per_type.setdefault(t, {"tp": 0, "fp": 0, "fn": 0})
        for item in got & gt_set:
            per_type[item[0]]["tp"] += 1
        for item in got - gt_set:
            per_type[item[0]]["fp"] += 1
        for item in gt_set - got:
            per_type[item[0]]["fn"] += 1
        status = result.get("status")
        if gt_verdict == "NOT_SAFE" and status == "SAFE_TO_SHIP":
            false_safe.append(name)
        if gt_verdict == "SAFE" and status == "SHIP_BLOCKED":
            false_block.append(name)
        cov = result.get("coverage") or {}
        per_fixture[name] = {
            "status": status,
            "gt_verdict": gt_verdict,
            "files_examined": cov.get("files_examined"),
            "files_total": cov.get("files_total"),
            "rung": (result.get("resolution") or {}).get("rung"),
        }
    for row in per_type.values():
        row["precision"] = round(row["tp"] / (row["tp"] + row["fp"]), 3) if row["tp"] + row["fp"] else None
        row["recall"] = round(row["tp"] / (row["tp"] + row["fn"]), 3) if row["tp"] + row["fn"] else None
    precision = tp / (tp + fp) if tp + fp else 0
    recall = tp / (tp + fn) if tp + fn else 0
    return {
        "source": source,
        "tp": tp, "fp": fp, "fn": fn,
        "precision": round(precision, 3),
        "recall": round(recall, 3),
        "false_safe": false_safe,
        "false_block": false_block,
        "per_type": dict(sorted(per_type.items())),
        "per_fixture": per_fixture,
        "bar_pass": recall >= 0.90 and not false_safe and not false_block,
    }


def main():
    sources = {}

    sources["inline_files"] = {
        name: resolve_and_scan(repo=name, files=fixture_files(name))
        for name in GT["verdicts"]
    }
    sources["archive_zip"] = {
        name: resolve_and_scan(repo=name, archive_b64=zip_b64(name))
        for name in GT["verdicts"]
    }
    sources["archive_tar_gz"] = {
        name: resolve_and_scan(repo=name, archive_b64=tar_b64(name))
        for name in GT["verdicts"]
    }

    with tempfile.TemporaryDirectory(prefix="rg-spotcheck-") as tmp:
        bares = make_bare_repos(tmp)
        install_local_clone_transport(bares)
        sources["github_url_clone"] = {
            name: resolve_and_scan(repo=f"https://github.com/fixture/{name}.git")
            for name in GT["verdicts"]
        }
        sources["gitlab_url_clone"] = {
            name: resolve_and_scan(repo=f"https://gitlab.com/fixture/{name}.git")
            for name in GT["verdicts"]
        }
        sources["generic_url_clone"] = {
            name: resolve_and_scan(repo=f"https://git.example.test/fixture/{name}.git")
            for name in GT["verdicts"]
        }
        wrong_host = resolve_and_scan(
            repo="https://gitlab.com/fixture/bad-01-secrets.git", provider="github")
        private_unlock = resolve_and_scan(
            repo="https://gitlab.com/fixture/private-repo.git")

    scored = {name: score_source(name, results) for name, results in sources.items()}

    # CVE capability probe: seeded lodash CVE-2021-23337 in bad-05.
    bad05_hits = hits(sources["inline_files"]["bad-05-deps-docs"])
    cve_probe = {
        "instance": "lodash CVE-2021-23337 (bad-05-deps-docs/package.json)",
        "detected": any(t == "vuln-dep-probe" for t, _ in bad05_hits),
        "note": "No CVE matching exists in the engine; excluded from denominators. "
                "Scope is Melvin's ruling (audit fix #8): OSV lookup sized 1-2 days "
                "vs scope-out copy. Listing copy states version hygiene only.",
    }

    report = {
        "fixtures": len(GT["verdicts"]),
        "ground_truth_instances_scored": len(INSTANCES),
        "sources": scored,
        "wrong_host": {"error": wrong_host.get("error"), "ok": wrong_host.get("ok")},
        "private_unlock": {
            "error": private_unlock.get("error"),
            "unlock_options": len(private_unlock.get("unlock") or []),
        },
        "cve_probe": cve_probe,
        "all_sources_bar_pass": all(s["bar_pass"] for s in scored.values()),
    }
    print(json.dumps(report, indent=2))
    return 0 if report["all_sources_bar_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
