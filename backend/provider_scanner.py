from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from scanner import (
    CORE_FILES,
    RULES_EXECUTED,
    SEVERITY_WEIGHTS,
    _calc_score,
    derive_gates_with_coverage,
    derive_status_with_coverage,
    describe_inconclusive,
    _run_checks,
)
from file_classification import coverage_note
from source_adapters import fetch_snapshot, normalize_provider_key


def scan_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Run the canonical checks over an already-fetched snapshot.

    Used by every source rung (provider clone, generic git, archive upload,
    inline files) so verdict semantics are identical across sources.
    """
    key = normalize_provider_key(str(snapshot.get("provider") or "generic_git"))
    file_map = snapshot.get("file_map") or {}
    findings, signals = _run_checks(file_map)
    for finding in findings:
        finding["source"] = f"live_{key}_scan"

    # A source that does not report coverage has not shown it was complete, so
    # it is recorded as unreported and can never produce a SAFE verdict.
    coverage = snapshot.get("coverage") or {
        "files_examined": len(file_map), "files_total": len(file_map),
        "truncated": True, "coverage_reported": False,
    }
    if int(coverage.get("files_examined") or 0) == 0:
        # Zero examined files is not a verdict (rail contract: an
        # ok:true result must never carry files_examined=0). Empty,
        # binary-only, or fetch-failed snapshots fail honestly;
        # partial coverage with >0 examined still verdicts as
        # INCONCLUSIVE via derive_status_with_coverage.
        return {
            "ok": False,
            "error": "NO_EXAMINABLE_FILES",
            "message": (
                "RepoGuard reached the repository but could not examine "
                "any file in it (empty repository, binary/oversize-only "
                "contents, or fetch failures). No verdict is claimed."
            ),
            "provider": key,
            "coverage": coverage,
            "retryable": int(coverage.get("fetch_failed") or 0) > 0,
        }
    score = _calc_score(findings)
    status = derive_status_with_coverage(score, findings, coverage)
    gates = derive_gates_with_coverage(signals, findings, coverage)
    inconclusive_reason = describe_inconclusive(status, coverage)
    repo_id = snapshot.get("repository_id") or "uploaded-repository"
    parts = [p for p in str(repo_id).split("/") if p]
    owner = "/".join(parts[:-1]) if len(parts) > 1 else None
    name = parts[-1] if parts else str(repo_id)

    return {
        "ok": True,
        "provider": key,
        "repo": {
            "provider": key,
            "owner": owner,
            "name": name,
            "fullName": repo_id,
            "url": snapshot.get("repository_url"),
            "defaultBranch": snapshot.get("default_branch"),
            "stars": None,
            "language": None,
            "description": None,
        },
        "commitSha": snapshot.get("commit_sha"),
        "commitTimestamp": snapshot.get("commit_timestamp"),
        "scanTime": datetime.now(timezone.utc).isoformat(),
        "filesScanned": list(file_map.keys()),
        "filesUnavailable": max(0, int(coverage.get("text_total", coverage.get("files_total") or 0)) - len(file_map)),
        "coverage": coverage,
        "rulesExecuted": RULES_EXECUTED,
        "findings": findings,
        "score": score,
        "scoreProjected": min(100, score + sum(
            SEVERITY_WEIGHTS.get(f.get("severity"), 0) for f in findings
        )),
        "status": status,
        "inconclusive_reason": inconclusive_reason,
        "coverage_note": coverage_note(coverage),
        "gates": gates,
        "snapshot": {
            "provider": key,
            "repository_id": repo_id,
            "repository_url": snapshot.get("repository_url"),
            "default_branch": snapshot.get("default_branch"),
            "commit_sha": snapshot.get("commit_sha"),
            "commit_timestamp": snapshot.get("commit_timestamp"),
            "visibility": snapshot.get("visibility"),
            "adapter_version": (snapshot.get("metadata") or {}).get("adapter_version"),
            "files": [
                {k: f.get(k) for k in ("path", "size", "content_hash")}
                for f in snapshot.get("files") or []
            ],
        },
    }


def scan_repo_provider(provider: str, repo_input: str, credentials: dict | None = None,
                       git_ref: str | None = None) -> dict[str, Any]:
    key = normalize_provider_key(provider)
    snapshot = fetch_snapshot(key, repo_input, CORE_FILES, credentials=credentials, git_ref=git_ref)
    if not snapshot.get("ok"):
        return snapshot
    return scan_snapshot(snapshot)
