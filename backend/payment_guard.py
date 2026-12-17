"""Fail-closed x402 payment configuration for the commerce app (audit fix #1).

Reconciles the v1 stack's guard (`x402_payments._validate_configuration`)
and PR #3's boundary hardening onto commerce_app_v2:

- `REPOGUARD_X402_ENABLED=1` with an absent/invalid pay-to, a non-allowlisted
  network, an insecure facilitator, or mainnet without the explicit interlock
  refuses startup (RuntimeError) — the process never serves paid routes free.
- Even without the enabled flag, paid routes are NEVER served free: when no
  valid payment configuration exists, `PaidRouteRefusalMiddleware` answers
  paid POSTs with 503 PAYMENT_NOT_CONFIGURED.
- Mainnet (`eip155:8453`) requires REPOGUARD_X402_ALLOW_MAINNET=1 AND a
  non-testnet facilitator. Gate 8 remains NOT GRANTED: mainnet stays off
  unless Melvin grants it and the operator sets both.
- `eip155:1337` (local proof chain) is accepted only with
  REPOGUARD_X402_ALLOW_LOCAL_CHAIN=1, for the local acceptance probe.
- Pay-to accepts REPOGUARD_PAY_TO or the v1 alias REPOGUARD_X402_PAY_TO, so
  a name mismatch cannot silently disable payments.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

BASE_SEPOLIA = "eip155:84532"
BASE_MAINNET = "eip155:8453"
LOCAL_CHAIN = "eip155:1337"
TESTNET_FACILITATOR = "https://x402.org/facilitator"
_EVM_ADDRESS_RE = re.compile(r"^0x[a-fA-F0-9]{40}$")


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def x402_enabled() -> bool:
    return _env_bool("REPOGUARD_X402_ENABLED", False)


def resolve_pay_to() -> str:
    return (
        os.environ.get("REPOGUARD_PAY_TO", "").strip()
        or os.environ.get("REPOGUARD_X402_PAY_TO", "").strip()
    )


@dataclass(frozen=True)
class PaymentConfig:
    pay_to: str
    network: str
    facilitator_url: str
    enabled: bool


def validate_payment_config() -> PaymentConfig:
    """Validate the payment boundary. Raises RuntimeError on any unsafe
    enabled configuration; returns a disabled config only when payments
    were never switched on (paid routes are still refused, see below)."""
    enabled = x402_enabled()
    pay_to = resolve_pay_to()
    network = os.environ.get("REPOGUARD_X402_NETWORK", BASE_SEPOLIA).strip()
    facilitator_url = os.environ.get(
        "REPOGUARD_X402_FACILITATOR_URL", TESTNET_FACILITATOR).strip()

    # A pay-to present in env is an intent to charge: validate it strictly
    # whether or not the enabled flag was also set.
    if enabled or pay_to:
        if not _EVM_ADDRESS_RE.fullmatch(pay_to):
            raise RuntimeError(
                "REPOGUARD_PAY_TO (or REPOGUARD_X402_PAY_TO) must be a valid "
                "0x-prefixed EVM address before paid routes can serve. "
                "Refusing to start fail-open."
            )
        allowed_networks = {BASE_SEPOLIA, BASE_MAINNET}
        if _env_bool("REPOGUARD_X402_ALLOW_LOCAL_CHAIN", False):
            allowed_networks.add(LOCAL_CHAIN)
        if network not in allowed_networks:
            raise RuntimeError(
                f"REPOGUARD_X402_NETWORK {network!r} is not permitted "
                f"(allowed: {sorted(allowed_networks)})."
            )
        local_facilitator = facilitator_url.startswith("http://127.0.0.1") or facilitator_url.startswith("http://localhost")
        if not facilitator_url.startswith("https://") and not (network == LOCAL_CHAIN and local_facilitator):
            raise RuntimeError("x402 facilitator URL must use HTTPS.")
        if network == BASE_MAINNET:
            if not _env_bool("REPOGUARD_X402_ALLOW_MAINNET", False):
                raise RuntimeError(
                    "Base mainnet is blocked until Gate 8 is granted and "
                    "REPOGUARD_X402_ALLOW_MAINNET=1 is set by the operator."
                )
            if facilitator_url == TESTNET_FACILITATOR:
                raise RuntimeError(
                    "x402.org facilitator is testnet-only; configure the CDP "
                    "facilitator before enabling Base mainnet."
                )
        return PaymentConfig(pay_to=pay_to, network=network,
                             facilitator_url=facilitator_url, enabled=True)

    return PaymentConfig(pay_to="", network=network,
                         facilitator_url=facilitator_url, enabled=False)


class PaidRouteRefusalMiddleware(BaseHTTPMiddleware):
    """Refuse paid routes when no payment middleware is installed.

    This is the fail-closed backstop: a missing/misspelled pay-to can no
    longer turn the commerce app into a free scanner.
    """

    def __init__(self, app, paid_paths: set[str], max_bytes_getter=None):
        super().__init__(app)
        self.paid_paths = paid_paths
        self.max_bytes_getter = max_bytes_getter

    async def dispatch(self, request, call_next):
        # Request-size refusal keeps precedence over payment refusal.
        if self.max_bytes_getter is not None:
            content_length = request.headers.get("content-length")
            if content_length:
                try:
                    if int(content_length) > int(self.max_bytes_getter()):
                        return JSONResponse(
                            status_code=413,
                            content={"error": "REQUEST_TOO_LARGE",
                                     "max_bytes": int(self.max_bytes_getter())},
                        )
                except (TypeError, ValueError):
                    return JSONResponse(status_code=400,
                                        content={"error": "INVALID_CONTENT_LENGTH"})
        if request.method.upper() == "POST" and request.url.path in self.paid_paths:
            return JSONResponse(
                status_code=503,
                content={
                    "error": "PAYMENT_NOT_CONFIGURED",
                    "message": (
                        "Paid routes are refused: the x402 payment boundary is "
                        "not configured on this deployment. No scan was performed "
                        "and no payment was taken."
                    ),
                },
            )
        return await call_next(request)
