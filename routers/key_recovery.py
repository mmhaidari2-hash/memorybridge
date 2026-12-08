"""Key-recovery endpoints (B6, owner decision O-4 option (a)).

Flow: start (slug + key_id) -> prove a one-time recovery code ->
24-hour delay -> complete (old key revoked, new key + 8 fresh codes
issued) or cancel (old API key or another recovery code).

There is NO email sender in this codebase, so no email is claimed
sent: the owner is notified via the audit trail (``key_recovery.*``
events) and the unauthenticated status endpoint, and every response
that opens a request carries the cancel copy.

Memories are untouched by this router by construction: no memory
writes anywhere in this file.
"""

from __future__ import annotations

import hmac
import secrets
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.auth_rate_limit import auth_fail_limiter, client_ip
from app.config import (
    CURRENT_API_KEY_HASH_VERSION,
    api_key_prefix,
    hash_service_api_key,
    hash_service_api_key_v1,
    verify_service_api_key_hash,
)
from app.database import get_db
from app.rate_limit import rate_limiter
from app.models import (
    KeyRecoveryRequest,
    RecoveryCode,
    ServiceApiKey,
    Tenant,
    utc_now,
)
from app.recovery_codes import (
    LOCK_MINUTES,
    MAX_FAILED_ATTEMPTS,
    RECOVERY_DELAY,
    hash_recovery_code,
    issue_recovery_codes,
)
from app.schemas import (
    EmergencyRevokeRequest,
    EmergencyRevokeResponse,
    OwnerRecoveryStatusResponse,
    RecoveryCancelRequest,
    RecoveryCompleteResponse,
    RecoveryProveRequest,
    RecoveryProveResponse,
    RecoveryStartRequest,
    RecoveryStartResponse,
    RecoveryStatusResponse,
)
from app.service_auth import verify_service_api_key

router = APIRouter(tags=["Key Recovery"])

# Statuses a request can sit in while it is still actionable. A
# completed/cancelled request is terminal: starting again creates a
# fresh request.
_NON_TERMINAL_STATUSES = ("awaiting_code", "pending_delay")

# Shown wherever a request is opened, so the real owner — who can
# still use the old key or another code — knows how to stop a
# recovery they did not ask for. There is no mail sender in this
# codebase, so this copy + the audit trail + the status endpoint are
# the whole notification (O-4 option (a)).
_CANCEL_COPY = (
    "If this request wasn't made by you, cancel it with your API key "
    "or another recovery code."
)

_NOT_FOUND = HTTPException(
    status_code=404, detail="Recovery request not found"
)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    """Naive-UTC datetime -> ISO-8601 with a trailing ``Z`` (or None)."""
    return dt.isoformat() + "Z" if dt is not None else None


def _get_request_or_404(db: Session, request_id: str) -> KeyRecoveryRequest:
    req = (
        db.query(KeyRecoveryRequest)
        .filter(KeyRecoveryRequest.id == request_id)
        .first()
    )
    if req is None:
        raise _NOT_FOUND
    return req


def _open_request_for_key(
    db: Session, api_key_id: str
) -> Optional[KeyRecoveryRequest]:
    """The key's non-terminal recovery request (newest), or None."""
    return (
        db.query(KeyRecoveryRequest)
        .filter(
            KeyRecoveryRequest.api_key_id == api_key_id,
            KeyRecoveryRequest.status.in_(_NON_TERMINAL_STATUSES),
        )
        .order_by(KeyRecoveryRequest.requested_at.desc())
        .first()
    )


def _tenant_slug(db: Session, tenant_id: str) -> str:
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    return tenant.slug if tenant is not None else tenant_id


def _audit(
    db: Session,
    req: KeyRecoveryRequest,
    *,
    action: str,
    outcome: str,
    resource_id: Optional[str] = None,
) -> None:
    """Audit one recovery step. Never carries codes, keys, or hashes."""
    record_audit(
        tenant_id=req.tenant_id,
        actor_type="key_recovery",
        actor_id=_tenant_slug(db, req.tenant_id),
        action=action,
        outcome=outcome,
        resource_type="key_recovery_request",
        resource_id=resource_id if resource_id is not None else req.id,
    )


def _status_response(req: KeyRecoveryRequest) -> RecoveryStatusResponse:
    return RecoveryStatusResponse(
        recovery_request_id=req.id,
        status=req.status,
        available_at=_iso(req.available_at),
        failed_attempts=req.failed_attempts,
        locked_until=_iso(req.locked_until),
    )


def _invalid_code_error(attempts_remaining: int) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={
            "error": "invalid_recovery_code",
            "attempts_remaining": attempts_remaining,
        },
    )


def _locked_error(req: KeyRecoveryRequest) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={
            "error": "recovery_locked",
            "locked_until": _iso(req.locked_until),
            "attempts_remaining": 0,
        },
    )


def _unused_codes(db: Session, api_key_id: str) -> list[RecoveryCode]:
    """Codes of this key that are neither used nor superseded."""
    return (
        db.query(RecoveryCode)
        .filter(
            RecoveryCode.api_key_id == api_key_id,
            RecoveryCode.used_at.is_(None),
            RecoveryCode.superseded_at.is_(None),
        )
        .all()
    )


def _find_matching_code(
    db: Session, api_key_id: str, code: str
) -> Optional[RecoveryCode]:
    """Find the unused code matching ``code``, or None.

    The presented code is hashed once; the hash is compared
    (constant-time) against EVERY unused candidate — the loop never
    short-circuits, so nothing about which code matched (or whether
    one did) leaks through timing.
    """
    presented_hash = hash_recovery_code(code)
    match: Optional[RecoveryCode] = None
    for candidate in _unused_codes(db, api_key_id):
        if hmac.compare_digest(presented_hash, candidate.code_hash):
            match = candidate
    return match


def _verify_old_api_key(db: Session, tenant_id: str, presented: str) -> bool:
    """Check a presented old API key against THIS tenant's active keys.

    Same verification internals as ``app.service_auth`` (v1 plain
    SHA-256 or v2 peppered HMAC, version-aware), but scoped to one
    tenant and without the auth middleware's rate limiting, tenant
    gating, or ``last_used_at`` bookkeeping — cancel must stay
    usable even for a key whose tenant is mid-recovery. Env
    bootstrap keys have no DB row and never verify here.
    """
    v1_hash = hash_service_api_key_v1(presented)
    v2_hash = hash_service_api_key(presented)
    db_key = (
        db.query(ServiceApiKey)
        .filter(ServiceApiKey.key_hash.in_([v1_hash, v2_hash]))
        .first()
    )
    if db_key is None:
        return False
    if not verify_service_api_key_hash(
        presented, db_key.key_hash, db_key.key_hash_version
    ):
        return False
    return db_key.tenant_id == tenant_id and db_key.status == "active"


@router.post(
    "/key-recovery/start",
    response_model=RecoveryStartResponse,
    status_code=201,
)
def start_recovery(
    payload: RecoveryStartRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Open a recovery request for (slug, key_id), or return the open one.

    Unknown slug, unknown/mismatched key_id, revoked key, or inactive
    tenant all return the identical 404 — no oracle for which part
    was wrong. 404s are not audited: there is no identifiable tenant.
    """
    rate_limiter.check(f"key-recovery-start:{client_ip(request)}")

    tenant = db.query(Tenant).filter(Tenant.slug == payload.slug).first()
    if tenant is None:
        raise _NOT_FOUND
    key = (
        db.query(ServiceApiKey)
        .filter(
            ServiceApiKey.id == payload.key_id,
            ServiceApiKey.tenant_id == tenant.id,
        )
        .first()
    )
    if key is None or key.status != "active" or tenant.status != "active":
        raise _NOT_FOUND

    # Idempotent per key: a non-terminal request already open for
    # this key is returned instead of creating a duplicate.
    existing = (
        db.query(KeyRecoveryRequest)
        .filter(
            KeyRecoveryRequest.api_key_id == key.id,
            KeyRecoveryRequest.status.in_(_NON_TERMINAL_STATUSES),
        )
        .first()
    )
    if existing is not None:
        _audit(db, existing, action="key_recovery.start", outcome="success")
        return RecoveryStartResponse(
            recovery_request_id=existing.id,
            status=existing.status,
            message=(
                "A recovery request is already open for this key. "
                + _CANCEL_COPY
            ),
        )

    req = KeyRecoveryRequest(
        tenant_id=tenant.id,
        api_key_id=key.id,
        status="awaiting_code",
        failed_attempts=0,
    )
    db.add(req)
    db.commit()
    db.refresh(req)
    _audit(db, req, action="key_recovery.start", outcome="success")
    return RecoveryStartResponse(
        recovery_request_id=req.id,
        status=req.status,
        message=(
            "Recovery request created. Prove one of your recovery codes "
            "to start the 24-hour wait for a new key. " + _CANCEL_COPY
        ),
    )


@router.post(
    "/key-recovery/{request_id}/prove",
    response_model=RecoveryProveResponse,
)
def prove_recovery_code(
    request_id: str,
    payload: RecoveryProveRequest,
    db: Session = Depends(get_db),
):
    """Prove a recovery code, starting the 24-hour delay on success.

    Wrong codes count toward a 5-attempt lockout: the 5th wrong
    attempt locks the request for 15 minutes and returns 429 at
    once; attempts while locked return 429 without counting.
    """
    req = _get_request_or_404(db, request_id)
    if req.status != "awaiting_code":
        raise HTTPException(
            status_code=409, detail={"error": "recovery_wrong_state"}
        )
    now = utc_now()
    if req.locked_until is not None and req.locked_until > now:
        raise _locked_error(req)
    if req.locked_until is not None and req.locked_until <= now:
        # The lock has expired: the owner gets a fresh set of
        # attempts instead of re-locking on the next wrong code.
        req.failed_attempts = 0
        req.locked_until = None

    matched = _find_matching_code(db, req.api_key_id, payload.code)
    if matched is None:
        req.failed_attempts += 1
        db.commit()
        _audit(db, req, action="key_recovery.prove_failed", outcome="failure")
        if req.failed_attempts >= MAX_FAILED_ATTEMPTS:
            req.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            db.commit()
            _audit(db, req, action="key_recovery.locked", outcome="failure")
            raise _locked_error(req)
        raise _invalid_code_error(
            attempts_remaining=MAX_FAILED_ATTEMPTS - req.failed_attempts
        )

    # Burn the proved code and open the 24-hour delay.
    matched.used_at = now
    req.code_hash_used = matched.code_hash
    req.status = "pending_delay"
    req.available_at = now + RECOVERY_DELAY
    db.commit()
    db.refresh(req)
    _audit(db, req, action="key_recovery.prove_ok", outcome="success")
    return RecoveryProveResponse(
        recovery_request_id=req.id,
        status=req.status,
        available_at=_iso(req.available_at),
        message=(
            "Code accepted. Your new key will be ready at "
            f"{_iso(req.available_at)}. Your old key still works until "
            "then. " + _CANCEL_COPY
        ),
    )


@router.post(
    "/key-recovery/emergency-revoke",
    response_model=EmergencyRevokeResponse,
)
def emergency_revoke(
    payload: EmergencyRevokeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Revoke a leaked/lost key NOW by proving one recovery code.

    No API key is needed — the key being revoked is the compromised
    one. The code is verified with the same HMAC check, burn-on-use,
    and 5-attempt/15-minute lock counting as the prove step (the
    counting lives on the key's open recovery request, created here
    if none is open). On success the code is burned, the key is
    revoked immediately, and the request moves to ``pending_delay``:
    the 24-hour delay still applies to ISSUING the replacement key
    (complete the returned request after ``completes_at``), never to
    revoking the compromised one. A request already in
    ``pending_delay`` keeps its original ``completes_at``.

    Unknown slug, unknown/mismatched key_id, inactive tenant/key,
    and a wrong code all return the identical 404 — no oracle. The
    only distinguishable failure is the lockout (429 with
    ``locked_until``), exactly as in prove. Failed attempts also
    feed the per-IP failed-auth bucket.
    """
    ip = client_ip(request)
    auth_fail_limiter.check(ip)
    rate_limiter.check(f"key-recovery-emergency-revoke:{ip}")

    tenant = db.query(Tenant).filter(Tenant.slug == payload.slug).first()
    key = None
    if tenant is not None:
        key = (
            db.query(ServiceApiKey)
            .filter(
                ServiceApiKey.id == payload.key_id,
                ServiceApiKey.tenant_id == tenant.id,
            )
            .first()
        )
    if tenant is None or key is None or key.status != "active" or tenant.status != "active":
        auth_fail_limiter.record(ip)
        raise _NOT_FOUND

    now = utc_now()
    req = _open_request_for_key(db, key.id)
    if req is None:
        req = KeyRecoveryRequest(
            tenant_id=tenant.id,
            api_key_id=key.id,
            status="awaiting_code",
            failed_attempts=0,
        )
        db.add(req)
        db.flush()

    if req.locked_until is not None and req.locked_until > now:
        auth_fail_limiter.record(ip)
        raise _locked_error(req)
    if req.locked_until is not None and req.locked_until <= now:
        # Expired lock: fresh attempts, as in prove.
        req.failed_attempts = 0
        req.locked_until = None

    matched = _find_matching_code(db, key.id, payload.recovery_code)
    if matched is None:
        auth_fail_limiter.record(ip)
        if req.status == "awaiting_code":
            req.failed_attempts += 1
        db.commit()
        _audit(db, req, action="key_recovery.prove_failed", outcome="failure")
        if (
            req.status == "awaiting_code"
            and req.failed_attempts >= MAX_FAILED_ATTEMPTS
        ):
            req.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            db.commit()
            _audit(db, req, action="key_recovery.locked", outcome="failure")
            raise _locked_error(req)
        raise _NOT_FOUND

    # Burn the code, revoke the key at once, and start (or keep) the
    # 24-hour delay for the replacement key — one transaction.
    matched.used_at = now
    key.status = "revoked"
    key.revoked_at = now
    if req.status == "awaiting_code":
        req.code_hash_used = matched.code_hash
        req.status = "pending_delay"
        req.available_at = now + RECOVERY_DELAY
    db.commit()
    db.refresh(req)

    record_audit(
        tenant_id=tenant.id,
        actor_type="key_recovery",
        actor_id=tenant.slug,
        action="auth.key_emergency_revoked",
        outcome="success",
        resource_type="service_api_key",
        resource_id=key.id,
        request_id=request.headers.get("X-Request-ID"),
    )
    return EmergencyRevokeResponse(
        revoked=True,
        key_id=key.id,
        recovery_request_id=req.id,
        status=req.status,
        completes_at=_iso(req.available_at),
        message=(
            "Your API key has been revoked immediately and no longer "
            "works. Your replacement key will be ready at "
            f"{_iso(req.available_at)}: call POST "
            f"/v1/key-recovery/{req.id}/complete then to receive it."
        ),
    )


@router.get(
    "/key-recovery/status",
    response_model=OwnerRecoveryStatusResponse,
)
def owner_recovery_status(
    slug: str,
    key_id: str,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    """Owner view: is a recovery pending for MY key?

    Authenticated with the still-working API key; ``slug`` and
    ``key_id`` must match that key, so an owner can notice a
    recovery they did not start (and cancel it via the cancel
    endpoint with the returned request id). Any mismatch — wrong
    slug, wrong key_id, another tenant's key, an env key — is the
    same 404. There is no mail sender in this codebase, so this
    pull-based check (plus the audit trail) is the notification;
    push notification remains future work.

    Defined before ``/key-recovery/{request_id}`` so the literal
    ``status`` segment is not captured as a request id.
    """
    if auth.key_id is None or auth.key_id != key_id or auth.tenant_slug != slug:
        raise _NOT_FOUND
    req = _open_request_for_key(db, auth.key_id)
    if req is None:
        return OwnerRecoveryStatusResponse(recovery_pending=False)
    return OwnerRecoveryStatusResponse(
        recovery_pending=True,
        recovery_request_id=req.id,
        status=req.status,
        requested_at=_iso(req.requested_at),
        completes_at=_iso(req.available_at),
    )


@router.get(
    "/key-recovery/{request_id}",
    response_model=RecoveryStatusResponse,
)
def get_recovery_status(
    request_id: str,
    db: Session = Depends(get_db),
):
    """Public status of a recovery request (the id is an unguessable UUID).

    Carries no sensitive data — only the status, the delay end, the
    failed-attempt count, and the lockout end.
    """
    req = _get_request_or_404(db, request_id)
    return _status_response(req)


@router.post(
    "/key-recovery/{request_id}/cancel",
    response_model=RecoveryStatusResponse,
)
def cancel_recovery(
    request_id: str,
    payload: RecoveryCancelRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Cancel an open recovery request.

    Auth precedence: a valid old API key (``X-MemoryBridge-Key`` header) wins
    and burns nothing; otherwise a body recovery code is verified
    and BURNED on success. A present-but-invalid key is a 401 — the
    code path is not tried after it. Neither authenticating is a
    401. The header is read manually here (not via
    ``Depends(verify_service_api_key)``) so the body-code path can
    run at all.
    """
    req = _get_request_or_404(db, request_id)
    if req.status not in _NON_TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409, detail={"error": "recovery_wrong_state"}
        )

    presented_key = request.headers.get("x-memorybridge-key")
    if presented_key:
        if not _verify_old_api_key(db, req.tenant_id, presented_key):
            raise HTTPException(
                status_code=401, detail={"error": "invalid_credentials"}
            )
    else:
        matched = None
        if payload.code:
            matched = _find_matching_code(db, req.api_key_id, payload.code)
        if matched is None:
            raise HTTPException(
                status_code=401, detail={"error": "invalid_credentials"}
            )
        # The code that cancels is spent, like the code that proves.
        matched.used_at = utc_now()

    req.status = "cancelled"
    req.cancelled_at = utc_now()
    db.commit()
    db.refresh(req)
    _audit(db, req, action="key_recovery.cancel", outcome="success")
    return _status_response(req)


@router.post(
    "/key-recovery/{request_id}/complete",
    response_model=RecoveryCompleteResponse,
)
def complete_recovery(
    request_id: str,
    db: Session = Depends(get_db),
):
    """Finish a recovery after the 24-hour delay: revoke the old key,
    issue a new one with 8 fresh recovery codes, in one transaction.

    The new API key and recovery codes are returned ONCE, in this
    response only. Memories are untouched — no memory writes happen
    here.
    """
    req = _get_request_or_404(db, request_id)
    if req.status != "pending_delay":
        raise HTTPException(
            status_code=409, detail={"error": "recovery_wrong_state"}
        )
    now = utc_now()
    if req.available_at is None or now < req.available_at:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "recovery_not_ready",
                "available_at": _iso(req.available_at),
            },
        )

    old_key = (
        db.query(ServiceApiKey)
        .filter(ServiceApiKey.id == req.api_key_id)
        .first()
    )
    if old_key is None:
        raise _NOT_FOUND

    # One transaction: revoke old, issue new, supersede the old key's
    # unused codes, issue fresh codes for the new key, close the
    # request. A failure anywhere rolls all of it back.
    old_key.status = "revoked"
    old_key.revoked_at = now

    plaintext = f"mbs_{secrets.token_urlsafe(32)}"
    new_key = ServiceApiKey(
        tenant_id=req.tenant_id,
        name=old_key.name,
        key_prefix=api_key_prefix(plaintext),
        key_hash=hash_service_api_key(plaintext),
        key_hash_version=CURRENT_API_KEY_HASH_VERSION,
        status="active",
    )
    db.add(new_key)
    db.flush()

    for code in _unused_codes(db, old_key.id):
        code.superseded_at = now

    new_codes = issue_recovery_codes(db, req.tenant_id, new_key.id)

    req.status = "completed"
    req.completed_at = now
    db.commit()
    db.refresh(new_key)

    _audit(
        db,
        req,
        action="key_recovery.complete",
        outcome="success",
        resource_id=new_key.id,
    )
    return RecoveryCompleteResponse(
        tenant_id=req.tenant_id,
        key_id=new_key.id,
        api_key=plaintext,
        recovery_codes=new_codes,
        old_key_id=old_key.id,
        message=(
            "Your old key is revoked and a new key has been issued. "
            "Store the new key and recovery codes now — they are shown "
            "once and never stored in plain text."
        ),
    )
