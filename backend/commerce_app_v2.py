from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

import app as legacy
from commerce_contracts import provider_capabilities, remediation_view, safe_to_ship_view
from commerce_telemetry import record_event
from operational_alerts import emit_alert
from operational_readiness import operational_readiness
from runtime_identity import public_runtime_identity_view, require_runtime_identity, runtime_identity_view
from payment_operations import (
    CHALLENGED,
    FULFILLED,
    FULFILLMENT_FAILED_RETRIABLE,
    FULFILLMENT_FAILED_TERMINAL,
    FULFILLMENT_STARTED,
    PRESENTED,
    RECEIPT_ISSUED,
    SETTLED,
    SETTLEMENT_FAILED_RETRIABLE,
    SETTLEMENT_PENDING,
    VERIFIED,
    VERIFICATION_REJECTED,
    PaymentOperationError,
    begin_transaction,
    bind_presented_payment,
    canonical_request_hash,
    current_transaction_id,
    decode_settlement_header,
    get_by_idempotency,
    get_transaction,
    issue_receipt,
    metrics as payment_metrics,
    payment_proof_digest,
    record_control_event,
    reset_current_transaction,
    set_current_transaction,
    transition,
)
from launch_security import (
    ProviderCircuitBreaker,
    RequestRateLimiter,
    ScanConcurrencyGate,
    cors_origins,
    is_legacy_route_blocked,
    is_public_preview_only,
    provider_allowed_in_launch,
)
from product_catalog import PRODUCTS, discovery_catalog, get_product
from persistent_scan_cache import get as persistent_cache_get, put as persistent_cache_put, stats as persistent_cache_stats
from provenance import build_attestation, build_provenance
from provider_scanner import scan_repo_provider
from source_adapters import credentials_configured, normalize_provider_key, repo_head_identity
from payment_guard import PaidRouteRefusalMiddleware, validate_payment_config
from source_resolution import redact, resolve_and_scan

from x402.http import FacilitatorConfig, HTTPFacilitatorClient, PaymentOption
from x402.http.middleware.fastapi import PaymentMiddlewareASGI
from x402.http.types import RouteConfig
from x402.mechanisms.evm.exact import ExactEvmServerScheme
from x402.server import x402ResourceServer
from starlette.middleware.base import BaseHTTPMiddleware


app = FastAPI(title="RepoGuard Agent Commerce API", version="2.2.0")


@app.on_event("startup")
def validate_runtime_identity_on_startup() -> None:
    require_runtime_identity()

# Fail-closed payment boundary (audit fix #1): an enabled-but-invalid
# payment configuration refuses startup here, at import time.
PAYMENT_CONFIG = validate_payment_config()
X402_NETWORK = PAYMENT_CONFIG.network
X402_PAY_TO = PAYMENT_CONFIG.pay_to or None
X402_FACILITATOR_URL = PAYMENT_CONFIG.facilitator_url
MAX_REQUEST_BYTES = int(os.environ.get("REPOGUARD_MAX_REQUEST_BYTES", "16777216"))
MAX_CONCURRENT_SCANS = int(os.environ.get("REPOGUARD_MAX_CONCURRENT_SCANS", "4"))
REQUEST_RATE_LIMIT = int(os.environ.get("REPOGUARD_REQUEST_RATE_LIMIT", "120"))
REQUEST_RATE_WINDOW_SECONDS = int(os.environ.get("REPOGUARD_REQUEST_RATE_WINDOW_SECONDS", "60"))
PROVIDER_FAILURE_THRESHOLD = int(os.environ.get("REPOGUARD_PROVIDER_FAILURE_THRESHOLD", "3"))
PROVIDER_COOLDOWN_SECONDS = int(os.environ.get("REPOGUARD_PROVIDER_COOLDOWN_SECONDS", "30"))
SCAN_CONCURRENCY_GATE = ScanConcurrencyGate(MAX_CONCURRENT_SCANS)
REQUEST_RATE_LIMITER = RequestRateLimiter(REQUEST_RATE_LIMIT, REQUEST_RATE_WINDOW_SECONDS)
PROVIDER_CIRCUIT_BREAKER = ProviderCircuitBreaker(PROVIDER_FAILURE_THRESHOLD, PROVIDER_COOLDOWN_SECONDS)

_CORS_HEADERS = (
    "access-control-allow-origin",
    "access-control-allow-methods",
    "access-control-allow-headers",
    "access-control-allow-credentials",
    "access-control-expose-headers",
)


def _apply_hardened_cors(request: Request, response):
    for header in _CORS_HEADERS:
        if header in response.headers:
            del response.headers[header]

    origin = request.headers.get("origin")
    approved = cors_origins()
    if origin and origin in approved:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers[
            "Access-Control-Allow-Headers"
        ] = "Content-Type, Authorization, Payment-Signature, PAYMENT-SIGNATURE"
        vary = response.headers.get("Vary")
        response.headers["Vary"] = f"{vary}, Origin" if vary else "Origin"
    return response


def _apply_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    response.headers["Content-Security-Policy"] = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def launch_security_boundary(request: Request, call_next):
    if is_legacy_route_blocked(request.url.path):
        return _apply_security_headers(JSONResponse(
            status_code=410,
            content={
                "error": "LEGACY_ROUTE_DISABLED",
                "message": "This legacy/demo route is disabled on the hardened commerce service.",
            },
        ))

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                return _apply_security_headers(JSONResponse(
                    status_code=413,
                    content={"error": "REQUEST_TOO_LARGE", "max_bytes": MAX_REQUEST_BYTES},
                ))
        except ValueError:
            return _apply_security_headers(JSONResponse(
                status_code=400,
                content={"error": "INVALID_CONTENT_LENGTH"},
            ))

    if request.method.upper() == "POST" and request.url.path.startswith("/v1/repoguard/"):
        client_key = request.client.host if request.client else "unknown"
        rate_key = f"{client_key}:{request.url.path}"
        if not REQUEST_RATE_LIMITER.allow(rate_key):
            retry_after = REQUEST_RATE_LIMITER.retry_after(rate_key)
            emit_alert(
                "REQUEST_RATE_LIMITED",
                severity="WARNING",
                component="api",
                retryable=True,
                detail={"path": request.url.path, "retry_after_seconds": retry_after},
            )
            return _apply_security_headers(JSONResponse(
                status_code=429,
                content={
                    "error": "RATE_LIMITED",
                    "message": "Request rate limit exceeded. Retry later.",
                    "retry_after_seconds": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            ))

    response = await call_next(request)
    response = _apply_hardened_cors(request, response)
    return _apply_security_headers(response)


@app.get("/v1/health", include_in_schema=False)
def v1_health():
    return {
        "status": "ok" if PAYMENT_CONFIG.enabled else "degraded",
        "service": "RepoGuard",
        "api_version": "2.2.0",
        "provider_adapters": "active",
        "public_preview_only": is_public_preview_only(),
        "x402_configured": bool(X402_PAY_TO),
        "paid_routes_blocked": not PAYMENT_CONFIG.enabled,
        "max_concurrent_scans": MAX_CONCURRENT_SCANS,
        "runtime_identity": public_runtime_identity_view(),
        "persistent_cache": persistent_cache_stats(),
    }


class RepoCredentials(BaseModel):
    """Per-request buyer credentials. Used for this request only; never
    persisted, logged, cached, or echoed (see source_resolution.redact)."""
    kind: str = Field(default="token", max_length=64)
    token: str | None = Field(default=None, max_length=4096)
    username: str | None = Field(default=None, max_length=256)
    installation_id: str | None = Field(default=None, max_length=64)


class RepoRequest(BaseModel):
    repo: str = Field(default="", max_length=2048)
    provider: str | None = Field(default=None, max_length=64)
    source_url: str | None = Field(default=None, max_length=2048)
    archive_b64: str | None = Field(default=None, max_length=20_000_000)
    files: list[dict[str, Any]] | None = None
    credentials: RepoCredentials | None = None
    ref: str | None = Field(default=None, max_length=200)


class VerifyCommitRequest(RepoRequest):
    expected_commit_sha: str = Field(min_length=7, max_length=128)


_PAID_SKU_BY_PATH = {
    product.endpoint: product.sku for product in PRODUCTS.values() if product.paid
}


def _transaction_id(request: Request | None) -> str | None:
    if request is None:
        return None
    return getattr(request.state, "payment_transaction_id", None)


def _begin_fulfillment(request: Request | None) -> None:
    transaction_id = _transaction_id(request)
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx is None:
        raise HTTPException(status_code=500, detail={"error": "PAYMENT_TRANSACTION_MISSING"})
    if tx.state == PRESENTED:
        transition(transaction_id, VERIFIED)
        tx = get_transaction(transaction_id)
    if tx and tx.state == VERIFIED:
        transition(transaction_id, FULFILLMENT_STARTED)


def _complete_fulfillment(request: Request | None, payload: dict[str, Any], *, cache_hit: bool | None = None) -> None:
    transaction_id = _transaction_id(request)
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx and tx.state == FULFILLMENT_STARTED:
        transition(
            transaction_id,
            FULFILLED,
            cache_hit=cache_hit,
            response_json=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        )


def _fail_fulfillment(request: Request | None, code: str, *, retryable: bool) -> None:
    transaction_id = _transaction_id(request)
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx and tx.state in {VERIFIED, FULFILLMENT_STARTED}:
        transition(
            transaction_id,
            FULFILLMENT_FAILED_RETRIABLE if retryable else FULFILLMENT_FAILED_TERMINAL,
            failure_code=code,
            retryable=retryable,
        )


class PaymentOperationsBoundary(BaseHTTPMiddleware):
    """Outer boundary that prevents duplicate charge/fulfillment before x402 runs."""

    async def dispatch(self, request: Request, call_next):
        sku = _PAID_SKU_BY_PATH.get(request.url.path) if request.method.upper() == "POST" else None
        if not sku or not X402_PAY_TO:
            return await call_next(request)

        product = get_product(sku)
        try:
            raw_body = await request.body()
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except (UnicodeDecodeError, ValueError):
            body = {"_invalid_json_sha256": hashlib.sha256(raw_body).hexdigest() if raw_body else ""}

        request_hash = canonical_request_hash(sku=sku, body=body)
        idempotency_key = (request.headers.get("idempotency-key") or "").strip() or None
        proof = request.headers.get("payment-signature") or request.headers.get("x-payment")
        proof_digest = payment_proof_digest(proof)

        if idempotency_key:
            existing = get_by_idempotency(idempotency_key)
            if existing is not None:
                if existing.request_hash != request_hash or existing.sku != sku:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "IDEMPOTENCY_CONFLICT",
                            "transaction_id": existing.transaction_id,
                        },
                    )
                if existing.state in {SETTLED, RECEIPT_ISSUED} and existing.response_json:
                    payload = json.loads(existing.response_json)
                    response = JSONResponse(status_code=200, content=payload)
                    response.headers["X-RepoGuard-Transaction-ID"] = existing.transaction_id
                    response.headers["X-RepoGuard-Idempotent-Replay"] = "true"
                    if existing.receipt_id:
                        response.headers["X-RepoGuard-Receipt-ID"] = existing.receipt_id
                    return response
                if existing.state in {PRESENTED, VERIFIED, FULFILLMENT_STARTED}:
                    response = JSONResponse(
                        status_code=409,
                        content={
                            "error": "TRANSACTION_IN_PROGRESS",
                            "transaction_id": existing.transaction_id,
                            "state": existing.state,
                        },
                    )
                    response.headers["Retry-After"] = "2"
                    return response
                if existing.state in {FULFILLED, SETTLEMENT_PENDING}:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "error": "PAYMENT_RECONCILIATION_REQUIRED",
                            "transaction_id": existing.transaction_id,
                            "state": existing.state,
                            "message": "Do not submit another payment until settlement is reconciled.",
                        },
                    )

        transaction_id: str | None = None
        if proof_digest:
            try:
                tx = begin_transaction(
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    payment_digest=proof_digest,
                    sku=sku,
                    price_usd=product.price_usd,
                    network=X402_NETWORK,
                    facilitator_url=X402_FACILITATOR_URL,
                )
                if tx.state == CHALLENGED:
                    tx = bind_presented_payment(tx.transaction_id, proof_digest)
                transaction_id = tx.transaction_id
                request.state.payment_transaction_id = transaction_id
            except PaymentOperationError as exc:
                record_event(
                    "payment_replay_rejected" if exc.code == "REPLAY_REJECTED" else "payment_idempotency_conflict",
                    status_code=409,
                    network=X402_NETWORK,
                    detail={"sku": sku, "transaction_id": exc.transaction_id},
                )
                return JSONResponse(
                    status_code=409,
                    content={"error": exc.code, "transaction_id": exc.transaction_id},
                )

        context_token = set_current_transaction(transaction_id)
        try:
            response = await call_next(request)
        finally:
            reset_current_transaction(context_token)

        if not proof_digest and response.status_code == 402:
            try:
                tx = begin_transaction(
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    payment_digest=None,
                    sku=sku,
                    price_usd=product.price_usd,
                    network=X402_NETWORK,
                    facilitator_url=X402_FACILITATOR_URL,
                    challenged=True,
                )
                response.headers["X-RepoGuard-Transaction-ID"] = tx.transaction_id
                response.headers["X-RepoGuard-Idempotency-Key"] = tx.idempotency_key
            except PaymentOperationError:
                pass
            return response

        if transaction_id:
            settlement_value = response.headers.get("PAYMENT-RESPONSE") or response.headers.get("X-PAYMENT-RESPONSE")
            settlement = decode_settlement_header(settlement_value)
            tx = get_transaction(transaction_id)
            if settlement_value and tx and tx.state == FULFILLED:
                if bool(settlement.get("success", response.status_code < 400)):
                    tx = transition(transaction_id, SETTLEMENT_PENDING)
                    tx_hash = settlement.get("transaction") or settlement.get("transactionHash")
                    tx = transition(
                        transaction_id,
                        SETTLED,
                        transaction_hash=str(tx_hash) if tx_hash else None,
                        retryable=False,
                    )
                    tx = issue_receipt(transaction_id)
                    record_event(
                        "payment_receipt_issued",
                        status_code=response.status_code,
                        network=X402_NETWORK,
                        transaction_hash=tx.transaction_hash,
                        cache_hit=tx.cache_hit,
                        detail={"sku": sku, "transaction_id": transaction_id, "receipt_id": tx.receipt_id},
                    )
                else:
                    transition(
                        transaction_id,
                        SETTLEMENT_FAILED_RETRIABLE,
                        failure_code=str(settlement.get("errorReason") or settlement.get("error") or "SETTLEMENT_FAILED"),
                        retryable=True,
                    )
            elif tx and tx.state == FULFILLED and response.status_code >= 400:
                transition(
                    transaction_id,
                    SETTLEMENT_PENDING,
                    failure_code="SETTLEMENT_OUTCOME_UNKNOWN",
                    retryable=True,
                )
            elif tx and tx.state == PRESENTED and response.status_code == 402:
                transition(
                    transaction_id,
                    VERIFICATION_REJECTED,
                    failure_code="PAYMENT_VERIFICATION_REJECTED",
                    retryable=False,
                )

            tx = get_transaction(transaction_id)
            response.headers["X-RepoGuard-Transaction-ID"] = transaction_id
            if tx and tx.receipt_id:
                response.headers["X-RepoGuard-Receipt-ID"] = tx.receipt_id

        return response


def _provider_key(provider: str) -> str:
    return normalize_provider_key(provider)


def _require_active_provider(provider: str) -> str:
    key = _provider_key(provider)
    capabilities = provider_capabilities()
    if key not in capabilities:
        raise HTTPException(
            status_code=422,
            detail={"error": "UNSUPPORTED_PROVIDER", "provider": key, "providers": capabilities},
        )
    provider_info = capabilities[key]
    if provider_info.get("status") != "active":
        raise HTTPException(
            status_code=501,
            detail={
                "error": "PROVIDER_ADAPTER_NOT_ACTIVE",
                "provider": key,
                "status": provider_info.get("status"),
            },
        )
    if not provider_allowed_in_launch(provider_info):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "PUBLIC_PREVIEW_ONLY",
                "provider": key,
                "message": "Authenticated/private provider access is disabled for the current launch scope.",
            },
        )
    return key


def _identity(provider: str, repo: str) -> tuple[str, str | None, str]:
    if not PROVIDER_CIRCUIT_BREAKER.allow_call(provider):
        retry_after = PROVIDER_CIRCUIT_BREAKER.retry_after(provider)
        raise HTTPException(
            status_code=503,
            detail={"error": "PROVIDER_CIRCUIT_OPEN", "provider": provider},
            headers={"Retry-After": str(retry_after)},
        )
    try:
        return repo_head_identity(provider, repo)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"error": "INVALID_REPOSITORY", "message": str(exc)}) from exc
    except TimeoutError as exc:
        PROVIDER_CIRCUIT_BREAKER.record_failure(provider)
        raise HTTPException(status_code=504, detail={"error": "PROVIDER_TIMEOUT", "provider": provider}) from exc
    except RuntimeError as exc:
        PROVIDER_CIRCUIT_BREAKER.record_failure(provider)
        raise HTTPException(status_code=503, detail={"error": "ADAPTER_RUNTIME_ERROR", "message": str(exc)}) from exc


def _run_canonical_scan(body: RepoRequest, sku: str, request: Request | None = None) -> dict[str, Any]:
    _begin_fulfillment(request)
    if not SCAN_CONCURRENCY_GATE.try_acquire():
        _fail_fulfillment(request, "SCAN_CAPACITY_EXHAUSTED", retryable=True)
        emit_alert(
            "SCAN_CAPACITY_EXHAUSTED",
            severity="WARNING",
            component="scanner",
            transaction_id=_transaction_id(request),
            retryable=True,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "SCAN_CAPACITY_EXHAUSTED",
                "message": "RepoGuard scan capacity is temporarily full. Retry shortly.",
            },
            headers={"Retry-After": "2"},
        )
    try:
        return _run_canonical_scan_acquired(body, sku)
    except HTTPException as exc:
        _fail_fulfillment(request, str((exc.detail or {}).get("error", "SCAN_FAILED")) if isinstance(exc.detail, dict) else "SCAN_FAILED", retryable=exc.status_code >= 500)
        raise
    except Exception as exc:
        _fail_fulfillment(request, type(exc).__name__, retryable=True)
        emit_alert(
            "SCAN_EXECUTION_EXCEPTION",
            severity="ERROR",
            component="scanner",
            transaction_id=_transaction_id(request),
            retryable=True,
            detail={"exception_type": type(exc).__name__},
        )
        raise
    finally:
        SCAN_CONCURRENCY_GATE.release()


def _credentials_dict(body: RepoRequest) -> dict | None:
    if body.credentials is None:
        return None
    creds = {
        "kind": body.credentials.kind,
        "token": body.credentials.token,
        "username": body.credentials.username,
        "installation_id": body.credentials.installation_id,
    }
    return creds if (creds.get("token") or creds.get("installation_id")) else None


def _run_canonical_scan_acquired(body: RepoRequest, sku: str) -> dict[str, Any]:
    started = time.monotonic()
    credentials = _credentials_dict(body)
    credentialed = credentials is not None
    has_archive = bool(body.archive_b64 or body.files)
    provider = _provider_key(body.provider) if body.provider else None

    # Cache identity is only meaningful for public, non-credentialed,
    # URL/shorthand-addressed repositories. Credentialed and archive scans
    # are never cached and never served from cache (tenant isolation).
    repo_key = head_sha = identity_url = None
    cache_hit = False
    result = None
    if not credentialed and not has_archive and (body.repo or body.source_url):
        try:
            provider = _require_active_provider(body.provider or "github") if not body.source_url else provider
        except HTTPException:
            provider = provider  # ladder decides; cache identity is optional
        if provider:
            try:
                repo_key, head_sha, identity_url = _identity(provider, body.source_url or body.repo)
            except HTTPException:
                repo_key = head_sha = identity_url = None
            cached = persistent_cache_get(repo_key, head_sha) if (repo_key and head_sha) else None
            if cached is not None:
                result = cached
                cache_hit = True

    if result is None:
        try:
            result = resolve_and_scan(
                repo=body.repo or None,
                provider=body.provider,
                source_url=body.source_url,
                archive_b64=body.archive_b64,
                files=body.files,
                credentials=credentials,
                git_ref=body.ref,
            )
        except Exception as exc:
            if provider:
                PROVIDER_CIRCUIT_BREAKER.record_failure(provider)
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "SCAN_ERROR",
                    "provider": provider,
                    "message": f"Scan failed unexpectedly: {type(exc).__name__}",
                },
                headers={"Retry-After": "2"},
            ) from exc
        if (not credentialed and not has_archive and head_sha and repo_key
                and isinstance(result, dict) and result.get("ok")):
            persistent_cache_put(repo_key, head_sha, result)

    if not isinstance(result, dict):
        raise HTTPException(status_code=502, detail={"error": "INVALID_SCAN_RESULT", "provider": provider})
    if result.get("ok") is False:
        error_code = str(result.get("error") or "SCAN_FAILED")
        if error_code in {"NETWORK_ERROR", "RATE_LIMIT", "GITHUB_ERROR", "PROVIDER_TIMEOUT", "SCAN_ERROR"} and provider:
            PROVIDER_CIRCUIT_BREAKER.record_failure(provider)
        retryable = error_code in {"NETWORK_ERROR", "RATE_LIMIT", "GITHUB_ERROR", "PROVIDER_TIMEOUT", "SCAN_ERROR"}
        detail: dict[str, Any] = {"error": error_code, "message": redact(result.get("message"), credentials)}
        if result.get("unlock"):
            detail["unlock"] = result["unlock"]
        if result.get("resolution"):
            detail["resolution"] = result["resolution"]
        raise HTTPException(
            status_code=503 if retryable else 422,
            detail=detail,
            headers={"Retry-After": "2"} if retryable else None,
        )

    provider = str(result.get("provider") or provider or "github")
    result_repo = result.get("repo") if isinstance(result.get("repo"), dict) else {}
    repository = result_repo.get("fullName") or (repo_key.split(":", 1)[-1] if repo_key else None) or body.repo or "uploaded-repository"
    repository_url = result_repo.get("url") or result.get("repository_url") or identity_url
    effective_sha = result.get("commitSha") or head_sha

    PROVIDER_CIRCUIT_BREAKER.record_success(provider)

    provenance = build_provenance(
        provider=provider,
        repository=repository,
        repository_url=repository_url,
        commit_sha=effective_sha,
        result=result,
    )

    latency_ms = round((time.monotonic() - started) * 1000, 2)
    record_event(
        "product_fulfilled",
        status_code=200,
        network=X402_NETWORK,
        cache_hit=cache_hit,
        detail={
            "sku": sku,
            "provider": provider,
            "repository": repository,
            "scan_id": provenance["scan_id"],
            "latency_ms": latency_ms,
        },
    )

    return {
        "provider": provider,
        "repository": repository,
        "head_sha": effective_sha,
        "cache_hit": cache_hit,
        "latency_ms": latency_ms,
        "result": result,
        "provenance": provenance,
        "resolution": result.get("resolution"),
        "coverage": result.get("coverage"),
    }


@app.get("/v1/repoguard/operational-readiness", include_in_schema=False)
def internal_operational_readiness():
    if os.environ.get("REPOGUARD_INTERNAL", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
    return operational_readiness()


@app.get("/v1/repoguard/runtime-identity", include_in_schema=False)
def full_runtime_identity():
    if os.environ.get("REPOGUARD_INTERNAL", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
    return runtime_identity_view()


@app.get("/v1/repoguard/payment-operations/metrics", include_in_schema=False)
def payment_operations_metrics():
    if os.environ.get("REPOGUARD_INTERNAL", "").strip().lower() not in {"1", "true", "yes", "on"}:
        raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
    return {
        "service": "RepoGuard",
        "scope": "payment_operations",
        "network": X402_NETWORK,
        "metrics": payment_metrics(),
    }


@app.get("/v1/repoguard/products")
def products():
    return {
        "service": "RepoGuard",
        "positioning": "Deterministic pre-deployment assurance for agents and software pipelines.",
        "network": X402_NETWORK,
        "public_preview_only": is_public_preview_only(),
        "products": discovery_catalog(),
        "providers": provider_capabilities(),
    }


@app.post("/v1/repoguard/preflight")
def preflight(body: RepoRequest):
    from source_adapters import detect_provider_from_url

    credentials = _credentials_dict(body)
    target = body.source_url or body.repo
    detected = detect_provider_from_url(target) if target.lower().startswith(("https://", "http://")) else None
    provider = _provider_key(body.provider) if body.provider else (detected or ("generic_git" if target.lower().startswith("https://") else "github"))
    if body.archive_b64 or body.files:
        return {
            "provider": "archive" if body.archive_b64 else "inline_files",
            "supported": True,
            "adapter_status": "active",
            "reachable": True,
            "scan_available": True,
            "resolution_rung": "archive_upload" if body.archive_b64 else "inline_files",
            "products": discovery_catalog(),
        }
    if detected and body.provider and _provider_key(body.provider) not in {detected, "generic_git"}:
        return {
            "provider": provider,
            "supported": True,
            "reachable": False,
            "scan_available": False,
            "error": "HOST_MISMATCH",
            "message": f"URL host belongs to provider '{detected}'; resubmit with that provider or omit provider.",
            "products": discovery_catalog(),
        }
    capabilities = provider_capabilities()
    provider_info = capabilities.get(provider)
    if provider_info is None:
        return {
            "provider": provider,
            "supported": False,
            "scan_available": False,
            "products": discovery_catalog(),
        }

    if provider_info.get("status") != "active":
        return {
            "provider": provider,
            "supported": True,
            "adapter_status": provider_info.get("status"),
            "scan_available": False,
            "products": discovery_catalog(),
        }

    if not provider_allowed_in_launch(provider_info) and not credentials:
        return {
            "provider": provider,
            "supported": True,
            "adapter_status": "active",
            "scan_available": False,
            "error": "REPOSITORY_ACCESS_REQUIRED",
            "message": "This provider requires authenticated access. Resubmit with per-request credentials or an archive upload.",
            "unlock": [
                "per-request read-only token for this repository",
                "zip/tarball archive upload (archive_b64)",
            ],
            "provider_info": provider_info,
            "products": discovery_catalog(),
        }

    if provider_info.get("auth_required") and not credentials and not credentials_configured(provider):
        return {
            "provider": provider,
            "supported": True,
            "adapter_status": "active",
            "credentials_required": True,
            "credentials_configured": False,
            "scan_available": False,
            "provider_info": provider_info,
            "products": discovery_catalog(),
        }

    try:
        repo_key, head_sha, repository_url = repo_head_identity(provider, target, credentials=credentials)
        repository = repo_key.split(":", 1)[-1]
        payload = {
            "provider": provider,
            "supported": True,
            "adapter_status": "active",
            "reachable": bool(head_sha),
            "repository": repository,
            "repository_url": repository_url,
            "commit_sha": head_sha,
            "scan_available": bool(head_sha),
            "provider_info": provider_info,
            "products": discovery_catalog(),
        }
        if not head_sha:
            payload["error"] = "REPOSITORY_ACCESS_REQUIRED"
            payload["message"] = (
                "Repository was not reachable with the access granted so far. "
                "A paid scan will still be attempted through the full resolution "
                "ladder; grant access by any rung below to guarantee it.")
            payload["unlock"] = [
                "per-request read-only token for this repository",
                "zip/tarball archive upload (archive_b64)",
                "make the repository public, then resubmit",
            ]
        return payload
    except ValueError as exc:
        return {
            "provider": provider,
            "supported": True,
            "adapter_status": "active",
            "reachable": False,
            "scan_available": False,
            "error": "INVALID_REPOSITORY",
            "message": str(exc),
            "provider_info": provider_info,
            "products": discovery_catalog(),
        }
    except (TimeoutError, RuntimeError) as exc:
        return {
            "provider": provider,
            "supported": True,
            "adapter_status": "active",
            "reachable": False,
            "scan_available": False,
            "error": "PROVIDER_UNAVAILABLE",
            "message": str(exc),
            "provider_info": provider_info,
            "products": discovery_catalog(),
        }


@app.post("/v1/repoguard/verify")
def verify_commit(body: VerifyCommitRequest, request: Request):
    _begin_fulfillment(request)
    try:
        provider = _require_active_provider(body.provider)
        repo_key, current_sha, repository_url = _identity(provider, body.repo)
        matched = bool(current_sha and current_sha == body.expected_commit_sha)
        PROVIDER_CIRCUIT_BREAKER.record_success(provider)
        repository = repo_key.split(":", 1)[-1]
        payload = {
            "product": "verify_commit",
            "price_usd": get_product("verify_commit").price_usd,
            "provider": provider,
            "repository": repository,
            "repository_url": repository_url,
            "expected_commit_sha": body.expected_commit_sha,
            "current_commit_sha": current_sha,
            "matches": matched,
        }
        record_event(
            "product_fulfilled",
            status_code=200,
            network=X402_NETWORK,
            detail={"sku": "verify_commit", "provider": provider, "repository": repository, "matches": matched},
        )
        _complete_fulfillment(request, payload)
        return payload
    except HTTPException as exc:
        _fail_fulfillment(request, "VERIFY_COMMIT_FAILED", retryable=exc.status_code >= 500)
        raise


@app.post("/v1/repoguard/safe-to-ship")
def safe_to_ship(body: RepoRequest, request: Request):
    scan = _run_canonical_scan(body, "safe_to_ship", request)
    payload = {
        "product": "safe_to_ship",
        "price_usd": get_product("safe_to_ship").price_usd,
        "provider": scan["provider"],
        "repository": scan["repository"],
        **safe_to_ship_view(scan["result"], scan["provenance"]),
    }
    _complete_fulfillment(request, payload, cache_hit=scan["cache_hit"])
    return payload


@app.post("/v1/repoguard/scan")
def repo_scan(body: RepoRequest, request: Request):
    scan = _run_canonical_scan(body, "repo_scan", request)
    payload = {
        "service": "RepoGuard",
        "product": "repo_scan",
        "price_usd": get_product("repo_scan").price_usd,
        "network": X402_NETWORK,
        "provider": scan["provider"],
        "cache": {
            "hit": scan["cache_hit"],
            "repoHeadSha": scan["head_sha"],
            "ttlSeconds": persistent_cache_stats()["ttl_seconds"],
        },
        "provenance": scan["provenance"],
        "result": scan["result"],
    }
    _complete_fulfillment(request, payload, cache_hit=scan["cache_hit"])
    return payload


def _require_rail_internal(request: Request) -> str:
    """Gate for rail-internal delivery. The x402 rail settles payment on its
    own boundary and delivers through this endpoint so a buyer is never
    charged twice for one scan. Fail-closed: when RAIL_INTERNAL_SECRET is
    unset the endpoint does not exist (404); a wrong secret is also 404 so
    the surface is not enumerable. Returns the rail settlement tx (may be
    empty) for telemetry linkage."""
    secret = os.environ.get("RAIL_INTERNAL_SECRET", "")
    presented = request.headers.get("x-rail-internal-secret", "")
    if not secret or not presented or not hmac.compare_digest(presented, secret):
        raise HTTPException(status_code=404, detail={"error": "NOT_FOUND"})
    return (request.headers.get("x-rail-settlement-tx") or "").strip()[:80]


@app.post("/internal/repoguard/scan", include_in_schema=False)
def internal_repo_scan(body: RepoRequest, request: Request):
    """Rail-internal scan delivery: same canonical engine, no second charge.

    Runs the acquired scan path directly (concurrency gate + cache +
    provenance), skipping the payment-operations boundary because the rail
    already settled and issued the passport. Access outcomes surface as
    the same 422 detail the paid route returns; engine failures stay 503.
    """
    settlement_tx = _require_rail_internal(request)
    if not SCAN_CONCURRENCY_GATE.try_acquire():
        raise HTTPException(
            status_code=503,
            detail={
                "error": "SCAN_CAPACITY_EXHAUSTED",
                "message": "RepoGuard scan capacity is temporarily full. Retry shortly.",
            },
            headers={"Retry-After": "2"},
        )
    try:
        scan = _run_canonical_scan_acquired(body, "repo_scan")
    finally:
        SCAN_CONCURRENCY_GATE.release()
    record_event(
        "product_fulfilled",
        status_code=200,
        network=X402_NETWORK,
        cache_hit=scan["cache_hit"],
        detail={
            "sku": "repo_scan",
            "channel": "rail_internal",
            "rail_settlement_tx": settlement_tx or None,
            "provider": scan["provider"],
            "repository": scan["repository"],
            "scan_id": scan["provenance"]["scan_id"],
        },
    )
    return {
        "service": "RepoGuard",
        "product": "repo_scan",
        "channel": "rail_internal",
        "network": X402_NETWORK,
        "provider": scan["provider"],
        "cache": {
            "hit": scan["cache_hit"],
            "repoHeadSha": scan["head_sha"],
            "ttlSeconds": persistent_cache_stats()["ttl_seconds"],
        },
        "provenance": scan["provenance"],
        "result": scan["result"],
    }


@app.post("/v1/repoguard/explain")
def explain_findings(body: RepoRequest, request: Request):
    scan = _run_canonical_scan(body, "explain_findings", request)
    payload = {
        "product": "explain_findings",
        "price_usd": get_product("explain_findings").price_usd,
        "provider": scan["provider"],
        "repository": scan["repository"],
        "provenance": scan["provenance"],
        **remediation_view(scan["result"], scan["provenance"]["scan_id"]),
    }
    _complete_fulfillment(request, payload, cache_hit=scan["cache_hit"])
    return payload


@app.post("/v1/repoguard/attest")
def attest_scan(body: RepoRequest, request: Request):
    scan = _run_canonical_scan(body, "attest_scan", request)
    payload = {
        "product": "attest_scan",
        "price_usd": get_product("attest_scan").price_usd,
        "provider": scan["provider"],
        "repository": scan["repository"],
        "attestation": build_attestation(scan["provenance"]),
    }
    _complete_fulfillment(request, payload, cache_hit=scan["cache_hit"])
    return payload


async def _x402_after_verify(context) -> None:
    transaction_id = current_transaction_id()
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx and tx.state == PRESENTED:
        transition(transaction_id, VERIFIED)


async def _x402_verify_failure(context) -> None:
    transaction_id = current_transaction_id()
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx and tx.state == PRESENTED:
        transition(
            transaction_id,
            VERIFICATION_REJECTED,
            failure_code="PAYMENT_VERIFICATION_REJECTED",
            retryable=False,
        )
        emit_alert(
            "PAYMENT_VERIFICATION_REJECTED",
            severity="WARNING",
            component="payments",
            transaction_id=transaction_id,
            retryable=False,
        )


async def _x402_before_settle(context) -> None:
    transaction_id = current_transaction_id()
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if tx and tx.state == FULFILLED:
        transition(transaction_id, SETTLEMENT_PENDING)


async def _x402_after_settle(context) -> None:
    transaction_id = current_transaction_id()
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if not tx or tx.state != SETTLEMENT_PENDING:
        return
    result = getattr(context, "result", None)
    transaction_hash = getattr(result, "transaction", None) or getattr(result, "transaction_hash", None)
    tx = transition(
        transaction_id,
        SETTLED,
        transaction_hash=str(transaction_hash) if transaction_hash else None,
        retryable=False,
    )
    tx = issue_receipt(transaction_id)
    record_event(
        "payment_receipt_issued",
        status_code=200,
        network=X402_NETWORK,
        transaction_hash=tx.transaction_hash,
        cache_hit=tx.cache_hit,
        detail={"sku": tx.sku, "transaction_id": transaction_id, "receipt_id": tx.receipt_id},
    )


async def _x402_settle_failure(context) -> None:
    transaction_id = current_transaction_id()
    if not transaction_id:
        return
    tx = get_transaction(transaction_id)
    if not tx or tx.state != SETTLEMENT_PENDING:
        return
    error = getattr(context, "error", None) or getattr(context, "exception", None)
    message = str(error or "settlement failure")
    if "timeout" in message.lower():
        emit_alert(
            "SETTLEMENT_OUTCOME_UNKNOWN",
            severity="ERROR",
            component="payments",
            transaction_id=transaction_id,
            retryable=False,
            detail={"reconciliation_required": True},
        )
        record_control_event(
            "settlement_timeout_indeterminate",
            transaction_id=transaction_id,
            detail={"message": message[:256]},
        )
        return
    transition(
        transaction_id,
        SETTLEMENT_FAILED_RETRIABLE,
        failure_code="FACILITATOR_SETTLEMENT_FAILED",
        retryable=True,
    )
    emit_alert(
        "FACILITATOR_SETTLEMENT_FAILED",
        severity="ERROR",
        component="payments",
        transaction_id=transaction_id,
        retryable=True,
    )


if X402_PAY_TO:
    facilitator = HTTPFacilitatorClient(FacilitatorConfig(url=X402_FACILITATOR_URL))
    x402_server = x402ResourceServer(facilitator)
    evm_scheme = ExactEvmServerScheme()
    if X402_NETWORK == "eip155:1337":
        # Local proof chain only (payment_guard requires the explicit
        # REPOGUARD_X402_ALLOW_LOCAL_CHAIN=1 interlock): teach the scheme
        # the local MockUSDC asset so dollar prices parse.
        from x402.mechanisms.evm.exact.server import AssetAmount

        _local_asset = os.environ.get("REPOGUARD_LOCAL_USDC_ASSET", "").strip()

        def _local_money_parser(price, network):
            if str(network) != "eip155:1337" or not _local_asset:
                return None
            dollars = float(str(price).lstrip("$"))
            return AssetAmount(
                amount=str(int(round(dollars * 1_000_000))),
                asset=_local_asset,
                extra={"name": "USDC", "version": "2", "assetTransferMethod": "eip3009"},
            )

        evm_scheme.register_money_parser(_local_money_parser)
    x402_server.register(X402_NETWORK, evm_scheme)
    x402_server.on_after_verify(_x402_after_verify)
    x402_server.on_verify_failure(_x402_verify_failure)
    x402_server.on_before_settle(_x402_before_settle)
    x402_server.on_after_settle(_x402_after_settle)
    x402_server.on_settle_failure(_x402_settle_failure)

    paid_routes: dict[str, RouteConfig] = {}
    for product in PRODUCTS.values():
        if not product.paid:
            continue
        paid_routes[f"POST {product.endpoint}"] = RouteConfig(
            accepts=[
                PaymentOption(
                    scheme="exact",
                    pay_to=X402_PAY_TO,
                    price=f"${product.price_usd}",
                    network=X402_NETWORK,
                )
            ],
            mime_type="application/json",
            description=product.purpose,
        )

    app.add_middleware(PaymentMiddlewareASGI, routes=paid_routes, server=x402_server)
    app.add_middleware(PaymentOperationsBoundary)
else:
    # Fail-closed backstop (audit fix #1): without a valid payment boundary
    # the paid routes refuse service instead of serving free scans.
    app.add_middleware(
        PaidRouteRefusalMiddleware,
        paid_paths={product.endpoint for product in PRODUCTS.values() if product.paid},
        max_bytes_getter=lambda: MAX_REQUEST_BYTES,
    )


app.mount("/", legacy.app)
