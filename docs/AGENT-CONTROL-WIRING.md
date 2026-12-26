# Agent control wiring — RT-01/03/08 (RepoGuard, branch-only)
Dec 25, 2026. Base: canonical `repoguard-multisource-2026-12-17`
@cc25c717. No merge/deploy/mainnet/spend. Mode **off by default**;
Gate 8 NOT AUTHORIZED unchanged. Adds `cryptography` to
`backend/requirements.txt` (Ed25519 pins; HMAC never in enforce).

## What is wired
`backend/agent_control/` mounted in `commerce_app_v2.py` last =
outermost, ahead of `PaymentMiddlewareASGI`/`PaidRouteRefusalMiddleware`,
so unregistered agents halt before payment handling. Mapped: every
product endpoint (`repoguard:<action>`), `/internal/repoguard/scan`,
legacy `/api/scan`, `/api/demo-trigger`, `/api/demo-resolve` (no legacy
bypass). Health/products unmapped. Token: `X-Agent-Token`,
kind `agent_registration`, unexpired; verdict-token replay rejected.

## Turn on (operator, after Melvin ruling)
`AGENT_CONTROL_MODE=shadow|enforce` + `AGENT_CONTROL_CONFIG=<json>`
(schema in `agent_control/wiring.py`). Enforce: Ed25519 pins, registry
state, scaffold pin over `backend/**.py`, required paths
`backend/commerce_app_v2.py`, `backend/agent_control/fastapi_adapter.py`,
`backend/agent_control/gate.py`; startup halts on drift. Shadow first.
Enforce 403s every mapped caller without a registered token, including
current x402 buyers — registration rollout is part of the ruling.

## Residuals (why PARTIAL, not PASS)
In-process monitors/config keys, bearer token no mTLS, scaffold race
if writable, unanchored audit chain, Monitor B untuned,
Content-Length payload measure (chunked 411). Plus: repo is public
with `demo` default — landing on multisource does not change that
posture (separate decision).
