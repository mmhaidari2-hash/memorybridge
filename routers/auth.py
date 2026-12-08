import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.billing import enforce_and_meter
from app.config import CURRENT_API_KEY_HASH_VERSION, api_key_prefix, hash_service_api_key
from app.database import get_db
from app.metrics import metrics
from app.models import KeyRecoveryRequest, RecoveryCode, ServiceApiKey, Tenant, User, utc_now
from app.recovery_codes import issue_recovery_codes
from app.schemas import (
    SelfServeKeyRevokeResponse,
    SelfServeKeyRotateResponse,
    TokenCreate,
    TokenResponse,
)
from app.security import hash_token
from app.service_auth import verify_service_api_key

router = APIRouter(tags=["Auth"])


def _audit_metering_rejection(request: Request, auth: AuthContext, *, outcome: str) -> None:
    """Audit a 402 quota/subscription rejection — or a 403
    ``tenant_not_active`` rejection (G24, Phase B Wave 1) — on token
    creation.

    Same action string as the success row (``auth.token_create``), same
    resource type (``user``); the user row does not exist yet, so
    ``resource_id`` is None and no token material is ever in the row.
    The write is autonomous (``record_audit`` enqueues to the background
    worker), so it survives the caller transaction being discarded.
    (Was ``_audit_402``; renamed when the 403 half was added — same
    shape, same call sites.)
    """
    record_audit(
        db=None,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action="auth.token_create",
        outcome=outcome,
        resource_type="user",
        resource_id=None,
        request_id=request.headers.get("X-Request-ID"),
    )
    metrics.incr("memorybridge_requests_total", action="auth.token_create", outcome=outcome)


@router.post("/auth/token", response_model=TokenResponse, status_code=201)
def create_token(
    payload: TokenCreate,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    try:
        enforce_and_meter(db, auth.tenant_id)
    except HTTPException as exc:
        if exc.status_code == 402:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            _audit_metering_rejection(
                request, auth, outcome=detail.get("error") or "quota_exceeded"
            )
        elif exc.status_code == 403:
            # G24: same one-row trace as a 402 — reachable when the
            # tenant stops being active between auth and metering.
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            _audit_metering_rejection(
                request, auth, outcome=detail.get("error") or "tenant_not_active"
            )
        raise
    user_token = f"mb_{secrets.token_urlsafe(32)}"
    db_user = User(
        tenant_id=auth.tenant_id,
        user_token_hash=hash_token(user_token),
        full_name=payload.full_name,
    )
    db.add(db_user)
    db.commit()
    db.refresh(db_user)

    request_id = request.headers.get("X-Request-ID")
    record_audit(
        db,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action="auth.token_create",
        outcome="success",
        resource_type="user",
        resource_id=db_user.id,
        request_id=request_id,
    )
    metrics.incr("memorybridge_requests_total", action="auth.token_create", outcome="success")

    return TokenResponse(user_token=user_token, full_name=db_user.full_name)


# --- Self-serve key management (PR-C) ---------------------------------------
#
# Rotate/revoke act on the CALLER's key (the one that authenticated
# this request). Neither endpoint meters quota: an owner must always
# be able to kill a leaked key, even with an exhausted quota. Env
# bootstrap keys have no DB row to revoke and are operator-managed,
# so both endpoints refuse them with 403.

_NON_TERMINAL_RECOVERY_STATUSES = ("awaiting_code", "pending_delay")


def _require_db_key(db: Session, auth: AuthContext, *, action: str) -> ServiceApiKey:
    """The caller's active DB key, or the refusal for this endpoint.

    Env keys get a 403 (operator-managed). A DB key that stopped
    being active between authentication and here (concurrent revoke)
    gets a 409, mirroring the admin rotate endpoint.
    """
    if auth.key_source == "env" or auth.key_id is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "This API key is managed by the operator (environment) "
                f"and cannot be {action} via the API"
            ),
        )
    if auth.key_source == "rapidapi":
        # The marketplace channel authenticates through an internal
        # key the subscriber must never see: rotating would disclose
        # it (bypassing marketplace billing via the direct key path)
        # and revoking it would lock the tenant out permanently
        # (provisioning never re-mints a revoked internal key).
        raise HTTPException(
            status_code=403,
            detail=(
                "This API key is managed through your marketplace "
                f"subscription and cannot be {action} via the API"
            ),
        )
    key = db.query(ServiceApiKey).filter(ServiceApiKey.id == auth.key_id).first()
    if key is None or key.tenant_id != auth.tenant_id:
        raise HTTPException(status_code=404, detail="API key not found")
    if key.status != "active":
        raise HTTPException(status_code=409, detail="API key is no longer active")
    tenant = db.query(Tenant).filter(Tenant.id == key.tenant_id).first()
    if tenant is None or tenant.status != "active":
        raise HTTPException(status_code=403, detail="Tenant is not active")
    return key


def _open_recovery_request(db: Session, api_key_id: str):
    """The key's non-terminal recovery request, newest first, or None."""
    return (
        db.query(KeyRecoveryRequest)
        .filter(
            KeyRecoveryRequest.api_key_id == api_key_id,
            KeyRecoveryRequest.status.in_(_NON_TERMINAL_RECOVERY_STATUSES),
        )
        .order_by(KeyRecoveryRequest.requested_at.desc())
        .first()
    )


@router.post("/auth/keys/rotate", response_model=SelfServeKeyRotateResponse)
def rotate_own_key(
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """Replace the caller's key with a fresh v2 key, effective at once.

    One transaction: the old key is revoked, a new key is issued for
    the same tenant, the old key's unused recovery codes are
    superseded, fresh recovery codes are issued for the new key, and
    any recovery request still open for the old key is cancelled
    (the replacement it was waiting for now exists). The new key and
    codes are returned ONCE, in this response only — there is no
    overlap window, so switch clients before calling this.
    """
    old_key = _require_db_key(db, auth, action="rotated")
    now = utc_now()
    request_id = request.headers.get("X-Request-ID")

    old_key.status = "revoked"
    old_key.revoked_at = now

    plaintext = f"mbs_{secrets.token_urlsafe(32)}"
    new_key = ServiceApiKey(
        tenant_id=auth.tenant_id,
        name=old_key.name,
        key_prefix=api_key_prefix(plaintext),
        key_hash=hash_service_api_key(plaintext),
        key_hash_version=CURRENT_API_KEY_HASH_VERSION,
        status="active",
    )
    db.add(new_key)
    db.flush()

    # Recovery codes belong to a key: retire the old key's unused
    # codes and issue a fresh set for the new key, as recovery
    # completion does — otherwise the new key would be unrecoverable.
    unused_codes = (
        db.query(RecoveryCode)
        .filter(
            RecoveryCode.api_key_id == old_key.id,
            RecoveryCode.used_at.is_(None),
            RecoveryCode.superseded_at.is_(None),
        )
        .all()
    )
    for code in unused_codes:
        code.superseded_at = now
    new_codes = issue_recovery_codes(db, auth.tenant_id, new_key.id)

    cancelled_request_ids = []
    open_requests = (
        db.query(KeyRecoveryRequest)
        .filter(
            KeyRecoveryRequest.api_key_id == old_key.id,
            KeyRecoveryRequest.status.in_(_NON_TERMINAL_RECOVERY_STATUSES),
        )
        .all()
    )
    for req in open_requests:
        req.status = "cancelled"
        req.cancelled_at = now
        cancelled_request_ids.append(req.id)

    db.commit()
    db.refresh(new_key)

    record_audit(
        db,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action="auth.key_rotated",
        outcome="success",
        resource_type="service_api_key",
        resource_id=new_key.id,
        request_id=request_id,
    )
    for cancelled_id in cancelled_request_ids:
        record_audit(
            db,
            tenant_id=auth.tenant_id,
            actor_type="service_key",
            actor_id=auth.key_id or auth.key_prefix,
            action="key_recovery.cancel",
            outcome="success",
            resource_type="key_recovery_request",
            resource_id=cancelled_id,
            request_id=request_id,
        )
    metrics.incr("memorybridge_requests_total", action="auth.key_rotated", outcome="success")

    return SelfServeKeyRotateResponse(
        tenant_id=auth.tenant_id,
        key_id=new_key.id,
        api_key=plaintext,
        key_prefix=new_key.key_prefix,
        recovery_codes=new_codes,
        message=(
            "Your old key is revoked and a new key has been issued. "
            "Store the new key and recovery codes now — they are shown "
            "once and never stored in plain text."
        ),
    )


@router.post("/auth/keys/revoke", response_model=SelfServeKeyRevokeResponse)
def revoke_own_key(
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """Revoke the caller's key immediately (e.g. it leaked).

    The key stops working as soon as this returns. A recovery
    request is left open for the revoked key (created here if none
    is open) so the owner can still prove a recovery code and
    receive a replacement key after the usual 24-hour delay; its id
    is returned for the prove/complete calls. Owners who want a
    replacement with no gap should use rotate instead.
    """
    key = _require_db_key(db, auth, action="revoked")
    now = utc_now()
    request_id = request.headers.get("X-Request-ID")

    key.status = "revoked"
    key.revoked_at = now

    req = _open_recovery_request(db, key.id)
    created_request = False
    if req is None:
        req = KeyRecoveryRequest(
            tenant_id=auth.tenant_id,
            api_key_id=key.id,
            status="awaiting_code",
            failed_attempts=0,
        )
        db.add(req)
        created_request = True

    db.commit()
    db.refresh(req)

    record_audit(
        db,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action="auth.key_revoked",
        outcome="success",
        resource_type="service_api_key",
        resource_id=key.id,
        request_id=request_id,
    )
    if created_request:
        # Same row shape as a recovery start, so the open request is
        # never invisible in the audit trail.
        record_audit(
            db,
            tenant_id=auth.tenant_id,
            actor_type="key_recovery",
            actor_id=auth.tenant_slug,
            action="key_recovery.start",
            outcome="success",
            resource_type="key_recovery_request",
            resource_id=req.id,
            request_id=request_id,
        )
    metrics.incr("memorybridge_requests_total", action="auth.key_revoked", outcome="success")

    return SelfServeKeyRevokeResponse(
        key_id=key.id,
        status="revoked",
        recovery_request_id=req.id,
        message=(
            "Your API key is revoked and no longer works. To receive a "
            "replacement key, prove one of your recovery codes with "
            f"POST /v1/key-recovery/{req.id}/prove; the new key is "
            "issued after a 24-hour delay."
        ),
    )
