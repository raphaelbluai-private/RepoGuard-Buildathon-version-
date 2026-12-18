"""Rail-internal scan delivery endpoint (Dec 18, 2026).

The x402 rail settles payment on its own boundary and delivers through
/internal/repoguard/scan so a buyer is never charged twice. The endpoint
is fail-closed: unset secret -> 404, wrong secret -> 404, correct secret
-> canonical scan with no payment-operations involvement.
"""
import os

import pytest
from fastapi.testclient import TestClient

import commerce_app_v2 as appmod

SECRET = "test-rail-internal-secret"
SCAN_BODY = {
    "files": [
        {"path": "src/config.js", "content": 'const apiKey = "' + "sk_" + "live_" + "51H7exampleKEYvalue123456" + '";'},
        {"path": "src/server.js", "content": "const express = require('express');"},
    ]
}


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("RAIL_INTERNAL_SECRET", SECRET)
    return TestClient(appmod.app)


def test_internal_scan_requires_secret(client):
    r = client.post("/internal/repoguard/scan", json=SCAN_BODY)
    assert r.status_code == 404
    r = client.post(
        "/internal/repoguard/scan",
        json=SCAN_BODY,
        headers={"x-rail-internal-secret": "wrong"},
    )
    assert r.status_code == 404


def test_internal_scan_disabled_when_secret_unset(monkeypatch):
    monkeypatch.delenv("RAIL_INTERNAL_SECRET", raising=False)
    c = TestClient(appmod.app)
    r = c.post(
        "/internal/repoguard/scan",
        json=SCAN_BODY,
        headers={"x-rail-internal-secret": SECRET},
    )
    assert r.status_code == 404


def test_internal_scan_delivers_canonical_result(client):
    r = client.post(
        "/internal/repoguard/scan",
        json=SCAN_BODY,
        headers={
            "x-rail-internal-secret": SECRET,
            "x-rail-settlement-tx": "0xtestsettlement",
        },
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["channel"] == "rail_internal"
    assert payload["result"]["ok"] is True
    assert payload["result"]["status"] in {"SHIP_BLOCKED", "NEEDS_REVIEW", "SAFE_TO_SHIP", "INCONCLUSIVE"}
    assert payload["provenance"]["scan_id"]


def test_internal_scan_access_outcome_is_422_with_unlock(client, monkeypatch):
    # Hermetic: stub the engine's access outcome (private repo, no creds)
    # so the shared scan cache / network cannot change the answer.
    monkeypatch.setattr(
        appmod,
        "resolve_and_scan",
        lambda **kw: {
            "ok": False,
            "error": "REPOSITORY_ACCESS_REQUIRED",
            "message": "Repository is private.",
            "unlock": ["per-request read-only token for this repository"],
        },
    )
    r = client.post(
        "/internal/repoguard/scan",
        json={"repo": "private/thing"},
        headers={"x-rail-internal-secret": SECRET},
    )
    # A real access answer (422 + unlock guidance), never a fabricated
    # SAFE and never a 200.
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["error"] == "REPOSITORY_ACCESS_REQUIRED"
    assert detail["unlock"]
