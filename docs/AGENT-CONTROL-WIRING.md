# Agent control wiring — RT-01/03/08 (RepoGuard, branch-only)
Dec 25, 2026. Base: canonical `repoguard-multisource-2026-12-17`
@cc25c717. No deploy/mainnet/spend. Mode **off by default**;
Gate 8 NOT AUTHORIZED unchanged. Adds `cryptography` to
`backend/requirements.txt` (Ed25519 pins; HMAC never in enforce).

## What is wired
`backend/agent_control/` mounted in `commerce_app_v2.py` last =
outermost, ahead of `PaymentMiddlewareASGI`/`PaidRouteRefusalMiddleware`,
so unregistered agents halt before payment handling. Mapped: every
product endpoint (`repoguard:<action>`), `/internal/repoguard/scan`,
legacy `/api/scan`, `/api/demo-trigger`, `/api/demo-resolve` (no legacy
bypass). Health/products unmapped.

## PR #6 PARTIAL fixes (Dec 25)
- **Issuer allowlist (role-scoped):** pinning is not authorization.
  Enforce config must name `registration_issuers` and `scaffold_issuers`,
  disjoint from both monitor identities. Unknown issuers, monitor keys
  minting registrations, and registration issuers signing scaffold pins
  are all rejected fail-closed.
- **Signed requests, not bearer:** registration tokens are short-lived
  (≤1h), scope-bearing, and bind `agent_id` to the agent's Ed25519 key.
  Every gated request also carries `X-Agent-Timestamp` /
  `X-Agent-Nonce` / `X-Agent-Signature` over
  method/path/scope/body-hash/timestamp/nonce. Stolen token, captured
  request replay (nonce cache), stale timestamp, tampered body/path,
  and wrong agent key all halt.
- **Monitor process separation:** enforce requires both monitors as
  separate processes (`python -m agent_control.monitor_process
  --role rule|behavior --config <monitor-only.json> --socket <path>`);
  monitor private keys in the service config are rejected. Signed
  heartbeats (pinned key, monotonic seq, nonce echo, freshness) are
  verified at startup and per gate check; silence, forgery, replayed
  heartbeat, or disagreement HALTs. In-process monitors are shadow-only.

## Turn on (operator, after Melvin ruling)
`AGENT_CONTROL_MODE=shadow|enforce` + `AGENT_CONTROL_CONFIG=<json>`
(schema in `agent_control/wiring.py`); each monitor gets its own config
file held only by that process (schema in
`agent_control/monitor_process.py`). Enforce: Ed25519 pins, allowlists,
registry state, scaffold pin over `backend/**.py` (required paths incl.
`monitor_process.py`, `signing.py`, `wiring.py`, gate/adapter,
`commerce_app_v2.py`); startup halts on drift or monitor silence.
Shadow first. Enforce 403s every mapped caller without a registered,
signed request, including current x402 buyers — registration rollout
(agent keys issued per buyer/agent) is part of the ruling.

## Residuals (why live enforce is still a ruling, not a default)
Separate processes on one host ≠ separate hosts: host/root compromise,
live witness deployment/spend, scaffold check/use race if writable,
unanchored audit chain (RT-04), Monitor B tuning, and registration
rollout remain owed. Plus: repo public/demo posture unchanged
(separate decision). Merging this branch changes no live behavior
(mode off); turning enforce on is the gated step.
