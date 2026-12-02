import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.billing import enforce_and_meter
from app.database import get_db
from app.metrics import metrics
from app.models import User
from app.schemas import TokenCreate, TokenResponse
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
