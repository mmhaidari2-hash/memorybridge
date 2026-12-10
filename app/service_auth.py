import hashlib
import hmac
import logging
import re
import secrets
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.auth_rate_limit import auth_fail_limiter, client_ip
from app.billing import (
    current_period_key,
    ensure_plans,
    ensure_subscription,
    get_plan_by_code,
    period_bounds,
)
from app.config import (
    CURRENT_API_KEY_HASH_VERSION,
    api_key_prefix,
    get_settings,
    hash_service_api_key,
    hash_service_api_key_v1,
    hash_service_api_key_candidates,
    verify_service_api_key_hash_migrating,
)
from app.database import get_db
from app.models import Plan, ServiceApiKey, Tenant, utc_now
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


# --- RapidAPI marketplace channel -------------------------------------
# Rapid's runtime proxies every marketplace request and injects:
#   X-RapidAPI-Proxy-Secret — shared secret proving the request really
#     came through the marketplace (the only trustworthy signal; the
#     user/subscription headers alone are spoofable by anyone who finds
#     the origin).
#   X-RapidAPI-User — the subscriber's marketplace username.
#   X-RapidAPI-Subscription — the subscriber's current plan name.
# A verified subscriber is auto-provisioned a tenant on first sight and
# authenticated through an internal service key that never leaves the
# server. The direct x-memorybridge-key path below is unchanged.

_RAPIDAPI_PLAN_MAP = {
    "BASIC": "free",
    "PRO": "starter",
    "ULTRA": "growth",
    "MEGA": "growth",
    "CUSTOM": "free",
}

_RAPIDAPI_SLUG_MAX = 100


def _rapidapi_key_name(user: str) -> str:
    """Internal-key name marking a tenant as owned by this RapidAPI user."""
    return f"rapidapi:{user}"[:200]


def _rapidapi_slug_candidates(user: str) -> list[str]:
    base = re.sub(r"[^a-z0-9]+", "-", user.lower()).strip("-")
    if not base:
        base = hashlib.sha256(user.encode("utf-8")).hexdigest()[:12]
    slug = f"rapidapi-{base}"[:_RAPIDAPI_SLUG_MAX].rstrip("-")
    digest = hashlib.sha256(user.encode("utf-8")).hexdigest()[:8]
    suffixed = f"{slug[: _RAPIDAPI_SLUG_MAX - 9].rstrip('-')}-{digest}"
    return [slug, suffixed]


def _rapidapi_tenant_for_slug(db: Session, slug: str, user: str) -> Optional[Tenant]:
    """Return the tenant at ``slug`` only if it belongs to ``user``.

    Ownership is the internal key named ``rapidapi:<user>``. A slug held
    by anyone else (a direct signup, another marketplace user whose name
    sanitizes the same way) is a collision, not a match.
    """
    tenant = db.query(Tenant).filter(Tenant.slug == slug).first()
    if tenant is None:
        return None
    owned = (
        db.query(ServiceApiKey.id)
        .filter(
            ServiceApiKey.tenant_id == tenant.id,
            ServiceApiKey.name == _rapidapi_key_name(user),
        )
        .first()
    )
    return tenant if owned is not None else None


def _rapidapi_reject(
    db: Session,
    *,
    ip: str,
    request: Request,
    reason: str,
    detail: str,
    tenant_id: Optional[str] = None,
    key_prefix: Optional[str] = None,
    key_id: Optional[str] = None,
    status_code: int = 403,
) -> None:
    auth_fail_limiter.record(ip)
    _audit_or_log_auth_failure(
        db,
        tenant_id=tenant_id,
        key_prefix=key_prefix,
        key_id=key_id,
        request=request,
        reason=reason,
    )
    raise HTTPException(status_code=status_code, detail=detail)


def _provision_rapidapi_tenant(
    db: Session, *, user: str, plan_code: str
) -> tuple[Tenant, ServiceApiKey, bool]:
    """Find or create the tenant + internal key for a RapidAPI user.

    Idempotent: the slug lookup runs first, and creation happens inside
    a savepoint so a concurrent first request that wins the slug race
    is re-read instead of 500ing. All writes flush with commit=False
    semantics; the caller commits provisioning, plan sync, and
    last_used_at as one unit. Returns (tenant, key, created).
    """
    for slug in _rapidapi_slug_candidates(user):
        tenant = _rapidapi_tenant_for_slug(db, slug, user)
        if tenant is not None:
            key = (
                db.query(ServiceApiKey)
                .filter(
                    ServiceApiKey.tenant_id == tenant.id,
                    ServiceApiKey.name == _rapidapi_key_name(user),
                )
                .first()
            )
            if key is None:
                # Tenant exists but its internal key is gone (partial
                # provisioning): mint a fresh internal key. A revoked
                # key row still exists and is handled by the caller.
                key = _mint_rapidapi_key(db, tenant.id, user)
            return tenant, key, False
        if db.query(Tenant.id).filter(Tenant.slug == slug).first() is not None:
            continue  # slug held by someone else — try the suffixed one

        ensure_plans(db, commit=False)
        tenant = Tenant(
            name=f"RapidAPI {user}"[:200],
            slug=slug,
            status="active",
        )
        try:
            with db.begin_nested():
                db.add(tenant)
                db.flush()
                ensure_subscription(db, tenant.id, plan_code=plan_code, commit=False)
                key = _mint_rapidapi_key(db, tenant.id, user)
        except IntegrityError:
            winner = _rapidapi_tenant_for_slug(db, slug, user)
            if winner is None:
                continue
            key = (
                db.query(ServiceApiKey)
                .filter(
                    ServiceApiKey.tenant_id == winner.id,
                    ServiceApiKey.name == _rapidapi_key_name(user),
                )
                .first()
            )
            return winner, key, False
        return tenant, key, True

    # Both candidates collided with non-owned tenants (vanishingly
    # unlikely): fail closed rather than attach to a stranger's tenant.
    raise HTTPException(status_code=403, detail="RapidAPI authentication failed")


def _mint_rapidapi_key(db: Session, tenant_id: str, user: str) -> ServiceApiKey:
    # Generated server-side, stored only as its v2 hash, never returned
    # or logged — the marketplace subscriber never sees this key.
    plaintext = f"mbs_{secrets.token_urlsafe(32)}"
    key = ServiceApiKey(
        tenant_id=tenant_id,
        name=_rapidapi_key_name(user),
        key_prefix=api_key_prefix(plaintext),
        key_hash=hash_service_api_key(plaintext),
        key_hash_version=CURRENT_API_KEY_HASH_VERSION,
        status="active",
    )
    db.add(key)
    db.flush()
    return key


def _sync_rapidapi_plan(db: Session, tenant_id: str, plan_code: str) -> None:
    """Make the tenant's plan follow the marketplace subscription header.

    Flush-only (commit=False semantics): the caller commits plan sync
    together with provisioning and last_used_at. Stripe identifiers on
    the subscription row are left untouched.
    """
    sub = ensure_subscription(db, tenant_id, plan_code=plan_code, commit=False)
    current = db.query(Plan).filter(Plan.id == sub.plan_id).first()
    if current is not None and current.code == plan_code and sub.status in {
        "active",
        "trialing",
    }:
        return
    plan = get_plan_by_code(db, plan_code, commit=False)
    start, end = period_bounds(current_period_key())
    sub.plan_id = plan.id
    sub.status = "active"
    sub.current_period_start = start
    sub.current_period_end = end
    sub.updated_at = utc_now()
    db.add(sub)
    db.flush()


def _verify_rapidapi_request(
    request: Request,
    db: Session,
    *,
    ip: str,
    presented_secret: str,
    presented_user: Optional[str],
    presented_subscription: Optional[str],
) -> AuthContext:
    settings = get_settings()
    expected_secret = settings.rapidapi_proxy_secret
    if not expected_secret:
        _rapidapi_reject(
            db,
            ip=ip,
            request=request,
            reason="rapidapi_channel_disabled",
            detail="RapidAPI channel is disabled",
        )
    # Constant-time compare; the presented secret is never logged.
    # Compare as bytes: compare_digest raises TypeError on non-ASCII str,
    # and a raw non-ASCII header byte must be a clean 403, not a 500.
    if not hmac.compare_digest(
        presented_secret.encode("utf-8"), expected_secret.encode("utf-8")
    ):
        _rapidapi_reject(
            db,
            ip=ip,
            request=request,
            reason="rapidapi_proxy_secret_mismatch",
            detail="RapidAPI authentication failed",
        )

    user = (presented_user or "").strip()
    if not user:
        _rapidapi_reject(
            db,
            ip=ip,
            request=request,
            reason="rapidapi_missing_user",
            detail="RapidAPI authentication failed",
        )

    subscription = (presented_subscription or "BASIC").strip().upper()
    plan_code = _RAPIDAPI_PLAN_MAP.get(subscription, "free")

    tenant, key, created = _provision_rapidapi_tenant(
        db, user=user, plan_code=plan_code
    )

    if key.status != "active":
        # Mirror the direct DB-key path: a revoked internal key is a
        # 401, audited against the identifiable tenant.
        _rapidapi_reject(
            db,
            ip=ip,
            request=request,
            reason="key_not_active",
            detail="Invalid service API key",
            tenant_id=tenant.id,
            key_prefix=key.key_prefix,
            key_id=key.id,
            status_code=401,
        )
    if tenant.status != "active":
        _rapidapi_reject(
            db,
            ip=ip,
            request=request,
            reason="tenant_not_active",
            detail="Tenant is not active",
            tenant_id=tenant.id,
            key_prefix=key.key_prefix,
            key_id=key.id,
        )

    _sync_rapidapi_plan(db, tenant.id, plan_code)

    if not _tenant_rate_limit_exempt(request):
        rate_limiter.check(key.key_hash)
    key.last_used_at = utc_now()
    db.add(key)
    # One commit for provisioning + plan sync + last_used_at, mirroring
    # the direct DB-key path's commit of last_used_at in auth.
    db.commit()

    if created:
        record_audit(
            tenant_id=tenant.id,
            actor_type="rapidapi",
            actor_id=key.key_prefix,
            action="rapidapi.tenant_provisioned",
            outcome="success",
            resource_type="tenant",
            resource_id=tenant.id,
            request_id=request.headers.get("X-Request-ID"),
        )

    ctx = AuthContext(
        tenant_id=tenant.id,
        tenant_slug=tenant.slug,
        key_source="rapidapi",
        key_id=key.id,
        key_hash=key.key_hash,
        key_prefix=key.key_prefix,
    )
    request.state.auth = ctx
    return ctx


def verify_service_api_key(
    request: Request,
    x_memorybridge_key: Optional[str] = Header(default=None),
    x_rapidapi_proxy_secret: Optional[str] = Header(default=None),
    x_rapidapi_user: Optional[str] = Header(default=None),
    x_rapidapi_subscription: Optional[str] = Header(default=None),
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

    # RapidAPI marketplace traffic: the proxy-secret header's presence
    # selects the marketplace path (verified + auto-provisioned there).
    # Requests without it fall through to the direct key path below,
    # byte-for-byte unchanged.
    if x_rapidapi_proxy_secret is not None:
        return _verify_rapidapi_request(
            request,
            db,
            ip=ip,
            presented_secret=x_rapidapi_proxy_secret,
            presented_user=x_rapidapi_user,
            presented_subscription=x_rapidapi_subscription,
        )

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
    # Dual pepper lookup: keys issued before TOKEN_HASH_PEPPER was set
    # carry the legacy-pepper v2 hash. The row's stored version still
    # decides which formula must match.
    v2_candidates = hash_service_api_key_candidates(x_memorybridge_key)

    # 1) Durable DB-backed keys (revocable).
    db_key = (
        db.query(ServiceApiKey)
        .filter(ServiceApiKey.key_hash.in_([v1_hash, *v2_candidates]))
        .first()
    )
    if db_key is not None:
        key_ok, migrated_hash = verify_service_api_key_hash_migrating(
            x_memorybridge_key, db_key.key_hash, db_key.key_hash_version
        )
        if not key_ok:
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
        if migrated_hash is not None:
            # Pepper migration: the key verified under the legacy
            # pepper; store the current-pepper hash from now on.
            db_key.key_hash = migrated_hash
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
