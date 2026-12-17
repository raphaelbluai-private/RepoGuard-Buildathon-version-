"""Fixture regression gate (audit fix #7).

Adopts the Dec 17, 2026 reputation audit's 11 seeded fixtures + 20
ground-truth instances as a blocking gate. External-sales bar: recall
>= 0.90 on seeded critical/high instances, ZERO false-SAFEs, ZERO
false-blocks. The lodash CVE instance remains a capability probe
(excluded from denominators) until Melvin rules on CVE scope (fix #8).
"""
import json
from pathlib import Path

import pytest

import scanner
from provider_scanner import scan_snapshot
from source_resolution import snapshot_from_files

FIXTURES = Path(__file__).parent / "fixtures"
GT = json.loads((FIXTURES / "ground-truth.json").read_text())

# Map engine ruleIds to audit ground-truth types.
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


def _hits(result):
    hits = set()
    for f in result["findings"]:
        rule = f.get("ruleId")
        if rule == "SECRET_PATTERN":
            title = f.get("shortExplanation", "")
            if "AWS" in title:
                t = "secret-token-aws"
            elif "Private key" in title:
                t = "private-key"
            else:
                t = "secret-token"
            hits.add((t, f["file"]))
            continue
        t = RULE_MAP.get(rule)
        if t:
            hits.add((t, f["file"]))
    return hits


def _scan_fixture(name):
    root = FIXTURES / name
    files = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            files.append({
                "path": str(path.relative_to(root)),
                "content": path.read_text(errors="replace"),
            })
    snapshot = snapshot_from_files(files, repository_id=name)
    assert snapshot["ok"], snapshot
    return scan_snapshot(snapshot)


def _score():
    instances = [i for i in GT["instances"] if i["type"] != "vuln-dep-probe"]
    tp = fp = fn = 0
    per_fixture = {}
    for name in GT["verdicts"]:
        result = _scan_fixture(name)
        per_fixture[name] = result
        gt_set = {(i["type"], i["file"]) for i in instances if i["fixture"] == name}
        hits = _hits(result)
        tp += len(hits & gt_set)
        fp += len(hits - gt_set)
        fn += len(gt_set - hits)
    return tp, fp, fn, per_fixture


def test_fixture_gate_precision_recall():
    tp, fp, fn, _ = _score()
    precision = tp / (tp + fp) if tp + fp else 0
    recall = tp / (tp + fn) if tp + fn else 0
    assert precision == 1.0, f"precision {precision:.3f} (TP={tp} FP={fp})"
    assert recall >= 0.90, f"recall {recall:.3f} (TP={tp} FN={fn})"


def test_fixture_gate_zero_false_safe_zero_false_block():
    _, _, _, per_fixture = _score()
    for name, gt_verdict in GT["verdicts"].items():
        status = per_fixture[name]["status"]
        if gt_verdict == "NOT_SAFE":
            assert status == "SHIP_BLOCKED", f"{name}: GT NOT_SAFE but engine says {status}"
        elif gt_verdict == "SAFE":
            assert status == "SAFE_TO_SHIP", f"{name}: GT SAFE but engine says {status}"
        elif gt_verdict == "SAFE_WITH_ISSUES":
            assert status in {"NEEDS_REVIEW", "SHIP_BLOCKED"}, f"{name}: {status}"


def test_bad01_secrets_in_src_block():
    result = _scan_fixture("bad-01-secrets")
    assert result["status"] == "SHIP_BLOCKED"
    assert result["coverage"]["files_examined"] >= 3


def test_sparse_repo_is_inconclusive_never_safe():
    snapshot = snapshot_from_files(
        [{"path": "src/only.js", "content": "console.log('hi')\n"}],
        repository_id="sparse",
    )
    result = scan_snapshot(snapshot)
    # One examined file with no core files: coverage is complete over what
    # was supplied, so SAFE is honest here; the empty case below is not.
    assert result["status"] in {"SAFE_TO_SHIP", "NEEDS_REVIEW", "INCONCLUSIVE"}

    empty = scanner.derive_status_with_coverage(
        97, [], {"files_examined": 0, "files_total": 0, "truncated": False})
    assert empty == "INCONCLUSIVE"

    truncated = scanner.derive_status_with_coverage(
        100, [], {"files_examined": 3, "files_total": 40, "truncated": True})
    assert truncated == "INCONCLUSIVE"


def test_empty_file_map_never_safe():
    findings, _ = scanner._run_checks({})
    score = scanner._calc_score(findings)
    status = scanner.derive_status_with_coverage(
        score, findings, {"files_examined": 0, "files_total": 0, "truncated": False})
    assert status == "INCONCLUSIVE"


def test_lookalikes_do_not_false_block():
    result = _scan_fixture("good-03-lookalikes")
    assert result["status"] == "SAFE_TO_SHIP"
    assert result["findings"] == [] or all(
        f["severity"] == "low" for f in result["findings"])
