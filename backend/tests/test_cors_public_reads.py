"""CORS public-read battery (Dec 18, 2026 — RAPHAEL Oracle VR x402 Observatory).

Browser surfaces read RepoGuard health/products live; without
Access-Control-Allow-Origin they fall back to a snapshot. Scope:

- /v1/health + /v1/repoguard/products (unauthenticated public GETs):
  ACAO *, preflight 204
- paid routes: hardened allowlist unchanged — approved origins get
  payment headers in + PAYMENT-REQUIRED/PAYMENT-RESPONSE exposed and
  a working 204 preflight; unapproved origins get no CORS headers
  and their preflights fail closed
- internal-gated GETs (operational-readiness etc.): NOT public reads,
  no permissive CORS
"""
import pytest
from fastapi.testclient import TestClient

import commerce_app_v2 as appmod

ORIGIN = {"Origin": "https://vr.example.invalid"}
APPROVED = "https://buyer.example.invalid"


@pytest.fixture()
def client():
    return TestClient(appmod.app)


def test_health_carries_acao_star(client):
    r = client.get("/v1/health", headers=ORIGIN)
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "GET" in r.headers.get("access-control-allow-methods", "")


def test_products_carries_acao_star(client):
    r = client.get("/v1/repoguard/products", headers=ORIGIN)
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "*"


def test_public_read_preflight_204(client):
    r = client.options(
        "/v1/health",
        headers={**ORIGIN, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "content-type"},
    )
    assert r.status_code == 204
    assert r.headers.get("access-control-allow-origin") == "*"


def test_internal_gated_gets_are_not_public_reads(client, monkeypatch):
    monkeypatch.delenv("REPOGUARD_INTERNAL", raising=False)
    for path in ["/v1/repoguard/operational-readiness", "/v1/repoguard/runtime-identity", "/v1/repoguard/payment-operations/metrics"]:
        r = client.get(path, headers=ORIGIN)
        assert r.headers.get("access-control-allow-origin") != "*", path


def test_paid_preflight_unapproved_origin_fails_closed(client, monkeypatch):
    monkeypatch.delenv("REPOGUARD_CORS_ORIGINS", raising=False)
    r = client.options(
        "/v1/repoguard/scan",
        headers={**ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,payment-signature"},
    )
    assert r.headers.get("access-control-allow-origin") is None


def test_paid_preflight_approved_origin_gets_buyer_cors(client, monkeypatch):
    monkeypatch.setenv("REPOGUARD_CORS_ORIGINS", APPROVED)
    r = client.options(
        "/v1/repoguard/scan",
        headers={"Origin": APPROVED, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,payment-signature"},
    )
    assert r.status_code == 204
    assert r.headers.get("access-control-allow-origin") == APPROVED
    allow = r.headers.get("access-control-allow-headers", "").upper()
    assert "PAYMENT-SIGNATURE" in allow
    expose = r.headers.get("access-control-expose-headers", "").upper()
    assert "PAYMENT-REQUIRED" in expose
    assert "PAYMENT-RESPONSE" in expose


def test_paid_response_approved_origin_exposes_payment_headers(client, monkeypatch):
    monkeypatch.setenv("REPOGUARD_CORS_ORIGINS", APPROVED)
    r = client.post("/v1/repoguard/scan", json={"files": []}, headers={"Origin": APPROVED})
    assert r.headers.get("access-control-allow-origin") == APPROVED
    expose = r.headers.get("access-control-expose-headers", "").upper()
    assert "PAYMENT-REQUIRED" in expose


def test_internal_scan_has_no_cors(client):
    r = client.options(
        "/internal/repoguard/scan",
        headers={**ORIGIN, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"},
    )
    assert r.headers.get("access-control-allow-origin") is None


def test_internal_scan_no_cors_even_for_approved_origin(client, monkeypatch):
    monkeypatch.setenv("REPOGUARD_CORS_ORIGINS", APPROVED)
    r = client.options(
        "/internal/repoguard/scan",
        headers={"Origin": APPROVED, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"},
    )
    assert r.headers.get("access-control-allow-origin") is None
