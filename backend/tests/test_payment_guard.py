"""Fail-closed payment boundary tests (audit fix #1)."""
import subprocess
import sys

import pytest
from fastapi.testclient import TestClient

import commerce_app_v2
import payment_guard

VALID_PAY_TO = "0x000000000000000000000000000000000000dEaD"


def _clear_env(monkeypatch):
    for name in (
        "REPOGUARD_PAY_TO", "REPOGUARD_X402_PAY_TO", "REPOGUARD_X402_ENABLED",
        "REPOGUARD_X402_NETWORK", "REPOGUARD_X402_ALLOW_MAINNET",
        "REPOGUARD_X402_ALLOW_LOCAL_CHAIN", "REPOGUARD_X402_FACILITATOR_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def test_enabled_without_pay_to_refuses_startup(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("REPOGUARD_X402_ENABLED", "1")
    with pytest.raises(RuntimeError, match="Refusing to start fail-open"):
        payment_guard.validate_payment_config()


def test_invalid_pay_to_refuses_startup(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("REPOGUARD_PAY_TO", "not-an-address")
    with pytest.raises(RuntimeError):
        payment_guard.validate_payment_config()


def test_mainnet_blocked_without_interlock(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("REPOGUARD_PAY_TO", VALID_PAY_TO)
    monkeypatch.setenv("REPOGUARD_X402_NETWORK", "eip155:8453")
    with pytest.raises(RuntimeError, match="mainnet is blocked"):
        payment_guard.validate_payment_config()


def test_mainnet_blocked_with_testnet_facilitator(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("REPOGUARD_PAY_TO", VALID_PAY_TO)
    monkeypatch.setenv("REPOGUARD_X402_NETWORK", "eip155:8453")
    monkeypatch.setenv("REPOGUARD_X402_ALLOW_MAINNET", "1")
    with pytest.raises(RuntimeError, match="testnet-only"):
        payment_guard.validate_payment_config()


def test_v1_pay_to_alias_accepted(monkeypatch):
    _clear_env(monkeypatch)
    monkeypatch.setenv("REPOGUARD_X402_PAY_TO", VALID_PAY_TO)
    cfg = payment_guard.validate_payment_config()
    assert cfg.enabled and cfg.pay_to == VALID_PAY_TO


def test_unconfigured_paid_routes_refused_never_free():
    # The test process imports commerce_app_v2 without a pay-to: paid POSTs
    # must be refused (503), never served a free scan.
    client = TestClient(commerce_app_v2.app)
    response = client.post("/v1/repoguard/scan", json={"repo": "acme/widget"})
    assert response.status_code == 503
    assert response.json()["error"] == "PAYMENT_NOT_CONFIGURED"


def test_health_reports_blocked_paid_routes():
    client = TestClient(commerce_app_v2.app)
    body = client.get("/v1/health").json()
    assert body["x402_configured"] is False
    assert body["paid_routes_blocked"] is True
    assert body["status"] == "degraded"


def test_free_preflight_still_serves_when_unconfigured():
    client = TestClient(commerce_app_v2.app)
    response = client.post("/v1/repoguard/preflight", json={"repo": "acme/widget"})
    assert response.status_code == 200


def test_process_refuses_start_when_enabled_without_pay_to():
    proc = subprocess.run(
        [sys.executable, "-c", "import commerce_app_v2"],
        env={"PATH": "/usr/bin:/bin", "REPOGUARD_X402_ENABLED": "1",
             "PYTHONPATH": ".", "HOME": "/tmp"},
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode != 0
    assert "Refusing to start fail-open" in proc.stderr
