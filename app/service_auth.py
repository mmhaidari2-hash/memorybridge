import hmac
import logging
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.auth_rate_limit import auth_fail_limiter, client_ip
from app.config import (
    api_key_prefix,
    get_settings,
    hash_service_api_key,
    hash_service_api_key_v1,
    verify_service_api_key_hash,
)
from app.database import get_db
from app.models import ServiceApiKey, Tenant, utc_now
from app.rate_limit import rate_limiter
from app.bootstrap import ensure_default_tenant

# Security-event log for auth failures that cannot be audited (see
# _audit_or_log_auth_failure). Never carries a full key — at most the
# non-secret key prefix.
security_logger = logging.getLogger("memorybridge.security")


# F-R2-8 (polish, 1 Dec 2026): GET /v1/billing/status is read-only and
# cheap, but it shares verify_service_api_key with the memory routes, so
# the tenant rate limiter locked a rate-limited customer out of checking
# their own usage until the window cleared. Exempt just this path from
# the tenant (success-path) limiter. The failed-auth bucket (S3) still
# applies on this route — a bad key here still counts toward it — and
# authentication itself is unchanged (401 for a bad/missing key).
_RATE_LIMIT_EXEMPT_PATHS = frozenset({"/v1/billing/status"})


def _tenant_rate_limit_exempt(request: Request) -> bool:
    return request.url.path.rstrip("/") in _RATE_LIMIT_EXEMPT_PATHS


def _audit_or_log_auth_failure(
    db: Session,
    *,
    tenant_id: Optional[str],
    key_prefix: Optional[str],
    key_id: Optional[str] = None,
    request: Optional[Request] = None,
    reason: str,
) -> None:
    """Record a failed authentication attempt (F1a).

    Audited when — and only when — the presented key resolves to a tenant
    whose row exists: ``auth.verify_failed``, actor ``service_key``,
    actor_id the key prefix only (NEVER the full key or the presented
    token). The row's ``outcome`` carries the failure reason itself
    (``hash_mismatch`` / ``key_not_active`` / ``tenant_not_active``) —
    the same convention as the 402 audit, where outcome is the error
    code, and as ``memory.*`` outcomes (``not_found`` / ``conflict`` /
    ``decrypt_error``): ``AuditEvent`` has no free-text/detail column,
    so the reason cannot live anywhere else in the row, and a generic
    ``failed`` would force every reader back to the security log to
    tell a revoked key from a suspended tenant. ``AuditEvent.outcome``
    is a free-form ``String(32)`` and every reason above fits it, so
    this needs no schema change; there is no audit-read API, so no
    API contract changes either. ``AuditEvent.tenant_id`` is NOT NULL with a
    foreign key, so a failure with no identifiable tenant (unknown /
    garbage key, missing key, or a key whose tenant row is gone) must NOT
    be given a fabricated tenant_id: attributing an attacker's guess to
    an innocent tenant would corrupt that tenant's trail, and the insert
    would fail the FK on PostgreSQL. Those cases are logged to the
    security logger instead (prefix only), which is the honest
    limitation: the audit trail covers identifiable-tenant abuse, the
    security log covers the rest. This helper never raises: an audit
    failure must not turn a 401/403 into a 500.
    """
    request_id = None
    if request is not None:
        request_id = request.headers.get("X-Request-ID")
    if tenant_id is not None:
        tenant_exists = (
            db.query(Tenant).filter(Tenant.id == tenant_id).first() is not None
        )
        if tenant_exists:
            try:
                record_audit(
                    tenant_id=tenant_id,
                    actor_type="service_key",
                    actor_id=key_prefix,
                    action="auth.verify_failed",
                    outcome=reason,
                    resource_type="service_api_key",
                    resource_id=key_id,
                    request_id=request_id,
                )
            except Exception:
                security_logger.exception(
                    "auth_verify_failed_audit_error reason=%s key_prefix=%s",
                    reason,
                    key_prefix,
                )
            return
    security_logger.warning(
        "auth_verify_failed reason=%s key_prefix=%s request_id=%s",
        reason,
        key_prefix,
        request_id,
    )


def _compare_hash(supplied_hash: str, expected_hash: str) -> bool:
    return hmac.compare_digest(supplied_hash, expected_hash)


def verify_service_api_key(
    request: Request,
    x_memorybridge_key: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthContext:
    # S3 (F3): failed-auth bucket, checked BEFORE any key hashing or DB
    # lookup. Peek-only — a successful authentication never consumes
    # the bucket. Runs inside the dependency, so it covers every route
    # that depends on service auth (memory, billing, auth) and runs
    # after the Q5 concurrency guard (outermost middleware) without
    # touching it. A 429 here carries Retry-After.
    ip = client_ip(request)
    auth_fail_limiter.check(ip)

    if not x_memorybridge_key:
        auth_fail_limiter.record(ip)
        _audit_or_log_auth_failure(
            db, tenant_id=None, key_prefix=None, request=request, reason="missing_key"
        )
        raise HTTPException(status_code=401, detail="Missing service API key")

    settings = get_settings()
    # A stored key may be v1 (plain SHA-256) or v2 (peppered HMAC). Look
    # the presented key up under both formulas, then let the row's stored
    # version decide which formula must match — a hash that only matches
    # the other version's formula is an inconsistent row and fails closed.
    v1_hash = hash_service_api_key_v1(x_memorybridge_key)
    v2_hash = hash_service_api_key(x_memorybridge_key)

    # 1) Durable DB-backed keys (revocable).
    db_key = (
        db.query(ServiceApiKey)
        .filter(ServiceApiKey.key_hash.in_([v1_hash, v2_hash]))
        .first()
    )
    if db_key is not None:
        if not verify_service_api_key_hash(
            x_memorybridge_key, db_key.key_hash, db_key.key_hash_version
        ):
            # F1a: the row exists, so the tenant is identifiable — audit
            # the attempt (prefix only, never the presented key).
            auth_fail_limiter.record(ip)
            _audit_or_log_auth_failure(
                db,
                tenant_id=db_key.tenant_id,
                key_prefix=db_key.key_prefix,
                key_id=db_key.id,
                request=request,
                reason="hash_mismatch",
            )
            raise HTTPException(status_code=401, detail="Invalid service API key")
        supplied_hash = v2_hash if db_key.key_hash_version == 2 else v1_hash
        if db_key.status != "active":
            # F1a: revoked/suspended key whose row (and tenant) exist.
            auth_fail_limiter.record(ip)
            _audit_or_log_auth_failure(
                db,
                tenant_id=db_key.tenant_id,
                key_prefix=db_key.key_prefix,
                key_id=db_key.id,
                request=request,
                reason="key_not_active",
            )
            raise HTTPException(status_code=401, detail="Invalid service API key")

        tenant = db.query(Tenant).filter(Tenant.id == db_key.tenant_id).first()
        if tenant is None or tenant.status != "active":
            # F1a: tenant known from the key row when the row exists;
            # when it does not, _audit_or_log_auth_failure logs instead
            # of fabricating a tenant_id (FK on audit_events).
            auth_fail_limiter.record(ip)
            _audit_or_log_auth_failure(
                db,
                tenant_id=db_key.tenant_id,
                key_prefix=db_key.key_prefix,
                key_id=db_key.id,
                request=request,
                reason="tenant_missing" if tenant is None else "tenant_not_active",
            )
            raise HTTPException(status_code=403, detail="Tenant is not active")

        if not _tenant_rate_limit_exempt(request):
            rate_limiter.check(supplied_hash)
        db_key.last_used_at = utc_now()
        db.add(db_key)
        db.commit()

        ctx = AuthContext(
            tenant_id=tenant.id,
            tenant_slug=tenant.slug,
            key_source="db",
            key_id=db_key.id,
            key_hash=supplied_hash,
            key_prefix=db_key.key_prefix,
        )
        request.state.auth = ctx
        return ctx

    # 2) Bootstrap env keys → default tenant (for initial deploy / CI).
    # Env key hashes are computed at boot with the v2 formula, so the
    # presented key is compared as v2 here.
    supplied_hash = v2_hash
    env_valid = any(
        _compare_hash(supplied_hash, expected)
        for expected in settings.env_service_key_hashes
    )
    if not env_valid:
        # F1a: unknown/garbage key — no tenant can be identified, so
        # there is nothing honest to audit against; log (prefix only).
        auth_fail_limiter.record(ip)
        _audit_or_log_auth_failure(
            db,
            tenant_id=None,
            key_prefix=api_key_prefix(x_memorybridge_key),
            request=request,
            reason="unknown_key",
        )
        raise HTTPException(status_code=401, detail="Invalid service API key")

    tenant = ensure_default_tenant(db)
    if tenant.status != "active":
        # F1a: the presented key matched an env key, so the default
        # tenant is identifiable — audit the failure.
        auth_fail_limiter.record(ip)
        _audit_or_log_auth_failure(
            db,
            tenant_id=tenant.id,
            key_prefix=api_key_prefix(x_memorybridge_key),
            request=request,
            reason="tenant_not_active",
        )
        raise HTTPException(status_code=403, detail="Tenant is not active")

    if not _tenant_rate_limit_exempt(request):
        rate_limiter.check(supplied_hash)
    ctx = AuthContext(
        tenant_id=tenant.id,
        tenant_slug=tenant.slug,
        key_source="env",
        key_id=None,
        key_hash=supplied_hash,
        key_prefix=api_key_prefix(x_memorybridge_key),
    )
    request.state.auth = ctx
    return ctx


def verify_admin_api_key(
    request: Request,
    x_memorybridge_admin_key: Optional[str] = Header(default=None),
) -> str:
    settings = get_settings()
    if settings.admin_api_key_hash is None:
        raise HTTPException(status_code=503, detail="Admin API is not configured")

    # S3: the same failed-auth bucket as service keys. The admin key is
    # a single env secret (one HMAC, no DB lookup), but unlimited
    # guessing against it is the same class of problem, so it gets the
    # same pre-check. The 503 above still fires first when unconfigured.
    ip = client_ip(request)
    auth_fail_limiter.check(ip)

    if not x_memorybridge_admin_key:
        auth_fail_limiter.record(ip)
        raise HTTPException(status_code=401, detail="Missing admin API key")

    supplied = hash_service_api_key(x_memorybridge_admin_key)
    if not _compare_hash(supplied, settings.admin_api_key_hash):
        auth_fail_limiter.record(ip)
        raise HTTPException(status_code=401, detail="Invalid admin API key")

    rate_limiter.check(f"admin:{supplied}")
    return supplied
