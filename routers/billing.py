import re
import secrets
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth_context import AuthContext
from app.auth_rate_limit import client_ip
from app.billing import (
    ensure_plans,
    ensure_subscription,
    get_billing_snapshot,
    get_plan_by_code,
)
from app.config import CURRENT_API_KEY_HASH_VERSION, api_key_prefix, get_settings, hash_service_api_key
from app.database import get_db
from app.models import Plan, ServiceApiKey, Tenant
from app.rate_limit import rate_limiter
from app.recovery_codes import issue_recovery_codes
from app.schemas import (
    BillingConfigResponse,
    BillingStatusResponse,
    CheckoutRequest,
    CheckoutResponse,
    PlanInfo,
    SignupRequest,
    SignupResponse,
)
from app.service_auth import verify_service_api_key
from app import stripe_billing

router = APIRouter(tags=["Billing"])

RESERVED_SLUGS = frozenset(
    {
        "default",
        "admin",
        "api",
        "www",
        "billing",
        "health",
        "ready",
        "metrics",
        "assets",
        "v1",
    }
)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _billing_unavailable_error(*, not_configured_message: str) -> HTTPException:
    """503 for card checkout when billing is off.

    Distinguishes "not configured" (no keys / no price — the historic
    ``card_payments_not_configured``) from "configured but invalid"
    (bad price, one-time/non-USD price, Stripe unreachable —
    ``billing_not_configured`` carrying the validation reason), so a
    misconfiguration is never silently accepted.
    """
    error = stripe_billing.validate_stripe_config().error
    if error is not None:
        return HTTPException(
            status_code=503,
            detail={"error": "billing_not_configured", "message": error},
        )
    return HTTPException(
        status_code=503,
        detail={
            "error": "card_payments_not_configured",
            "message": not_configured_message,
        },
    )


@router.get("/billing/config", response_model=BillingConfigResponse)
def billing_config():
    settings = get_settings()
    return BillingConfigResponse(
        stripe_enabled=stripe_billing.stripe_enabled()
        and bool(settings.stripe_price_starter)
        and bool(settings.stripe_price_growth),
        paid_checkout_enabled=settings.paid_checkout_enabled,
        public_plans=["free", "starter", "growth"],
        signup_enabled=True,
    )


@router.get("/billing/plans", response_model=list[PlanInfo])
def list_public_plans(db: Session = Depends(get_db)):
    ensure_plans(db)
    plans = (
        db.query(Plan)
        .filter(Plan.is_public == 1)
        .order_by(Plan.monthly_price_cents.asc())
        .all()
    )
    return [
        PlanInfo(
            code=p.code,
            name=p.name,
            monthly_price_cents=p.monthly_price_cents,
            currency=p.currency,
            monthly_ops_limit=p.monthly_ops_limit,
            max_memories=p.max_memories,
        )
        for p in plans
    ]


@router.post("/billing/signup", response_model=SignupResponse, status_code=201)
def signup(payload: SignupRequest, request: Request, db: Session = Depends(get_db)):
    """Public self-serve signup: create tenant + API key, optionally start Stripe Checkout.

    Stripe is called *before* any DB writes so a slow payment-gateway round-trip
    never holds a pooled connection. Tenant/subscription/API key commit atomically.
    """
    try:
        # Bucket on the real client IP (trusted-proxy aware), not the
        # direct peer: behind Railway's edge every signup otherwise
        # shared the proxy's single bucket.
        rate_limiter.check(f"signup:{client_ip(request)}")

        if payload.slug in RESERVED_SLUGS:
            raise HTTPException(status_code=400, detail="Slug is reserved")
        if not EMAIL_RE.match(payload.email):
            raise HTTPException(status_code=400, detail="Invalid email")

        wants_paid = payload.plan_code in {"starter", "growth"}
        # Fast read-only check to prevent Stripe API abuse for duplicate slugs
        if db.query(Tenant.id).filter(Tenant.slug == payload.slug).first():
            raise HTTPException(status_code=409, detail="Company slug already exists")

        # Pre-generate so Stripe metadata can reference the tenant before DB insert.
        tenant_id = str(uuid.uuid4())
        plaintext_key = f"mbs_{secrets.token_urlsafe(32)}"
        checkout_url = None
        session_id = None
        message = "Tenant created on Free plan. Store your API key now — it will not be shown again."

        # External network I/O first — no open DB transaction / flush yet.
        if wants_paid:
            if not get_settings().paid_checkout_enabled:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "error": "paid_checkout_closed",
                        "message": "Paid checkout is temporarily closed while billing safeguards are completed. Free signup remains open.",
                    },
                )
            settings = get_settings()
            price_id = (
                settings.stripe_price_starter
                if payload.plan_code == "starter"
                else settings.stripe_price_growth
            )
            if not stripe_billing.stripe_enabled() or not price_id:
                raise _billing_unavailable_error(
                    not_configured_message="Card checkout is not configured yet. Choose Free, or ask an admin to assign a paid plan offline."
                )
            session = stripe_billing.create_checkout_session(
                tenant_id=tenant_id,
                tenant_slug=payload.slug,
                plan_code=payload.plan_code,
                stripe_price_id=price_id,
                customer_email=payload.email,
                idempotency_key=f"signup_slug_{payload.slug}",
            )
            checkout_url = session["checkout_url"]
            session_id = session["session_id"]
            message = (
                "Tenant created. Complete card checkout to activate the paid plan. "
                "Your API key works now on Free limits until payment succeeds."
            )

        ensure_plans(db, commit=False)

        tenant = Tenant(
            id=tenant_id,
            name=payload.company_name,
            slug=payload.slug,
            status="active",
        )
        db.add(tenant)
        db.flush()  # surface slug uniqueness before related inserts

        # Always start on Free until Stripe confirms payment (or stay Free).
        ensure_subscription(db, tenant.id, plan_code="free", commit=False)

        key = ServiceApiKey(
            tenant_id=tenant.id,
            name="default",
            key_prefix=api_key_prefix(plaintext_key),
            key_hash=hash_service_api_key(plaintext_key),
            key_hash_version=CURRENT_API_KEY_HASH_VERSION,
            status="active",
        )
        db.add(key)
        db.flush()  # populate key.id (column default) before recovery codes reference it

        # B6 key recovery (O-4 option (a)): issue one-time-use recovery
        # codes in the same transaction as tenant + key, so a failed
        # signup rolls them back too. Plaintext codes are returned once
        # in the response and never stored or logged.
        recovery_codes = issue_recovery_codes(db, tenant.id, key.id)

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Company slug already exists") from None
    except Exception:
        db.rollback()
        raise

    record_audit(
        db,
        tenant_id=tenant.id,
        actor_type="signup",
        actor_id=payload.email[:64],
        action="billing.signup",
        outcome="success",
        resource_type="tenant",
        resource_id=tenant.id,
        request_id=request.headers.get("X-Request-ID"),
    )

    return SignupResponse(
        tenant_id=tenant.id,
        slug=tenant.slug,
        plan_code="free" if not wants_paid else payload.plan_code,
        api_key=plaintext_key,
        key_id=key.id,
        recovery_codes=recovery_codes,
        checkout_url=checkout_url,
        session_id=session_id,
        message=message,
    )


@router.get("/billing/status", response_model=BillingStatusResponse)
def billing_status(
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    snap = get_billing_snapshot(db, auth.tenant_id)
    return BillingStatusResponse(**snap)


@router.post("/billing/checkout", response_model=CheckoutResponse)
def create_checkout(
    payload: CheckoutRequest,
    request: Request,
    db: Session = Depends(get_db),
    auth: AuthContext = Depends(verify_service_api_key),
):
    tenant = db.query(Tenant).filter(Tenant.id == auth.tenant_id).one()

    # Internal (founder) tenants have no billing relationship; refuse
    # checkout so one can never be charged by accident.
    if tenant.is_internal:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "internal_tenant",
                "message": "Internal tenants do not use card checkout.",
            },
        )

    plan = get_plan_by_code(db, payload.plan_code)
    if not get_settings().paid_checkout_enabled:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "paid_checkout_closed",
                "message": "Paid checkout is temporarily closed while billing safeguards are completed. Existing subscriptions are unaffected.",
            },
        )
    if not plan.stripe_price_id or not stripe_billing.stripe_enabled():
        raise _billing_unavailable_error(
            not_configured_message=f"Plan '{plan.code}' card checkout is not configured."
        )

    sub = ensure_subscription(db, auth.tenant_id)

    # O-2 policy (a): a tenant with a live Stripe subscription is repriced
    # in place (modify + proration) — never sent through Checkout again, so
    # no customer is ever double-charged monthly. modify_subscription_in_place
    # returns None when the stored subscription cannot be modified
    # (canceled / past_due / ...); only then do we fall through to Checkout,
    # which creates a fresh subscription. A stale stored subscription id
    # raises 503 there instead of creating a second subscription blindly.
    if sub.stripe_subscription_id:
        modified = stripe_billing.modify_subscription_in_place(
            tenant_id=auth.tenant_id,
            tenant_slug=tenant.slug,
            plan_code=plan.code,
            stripe_price_id=plan.stripe_price_id,
            stripe_subscription_id=sub.stripe_subscription_id,
        )
        if modified is not None:
            record_audit(
                db,
                tenant_id=auth.tenant_id,
                actor_type="service_key",
                actor_id=auth.key_id or auth.key_prefix,
                action=(
                    "billing.subscription_modified"
                    if modified["action"] == "subscription_modified"
                    else "billing.checkout_no_change"
                ),
                outcome="success",
                resource_type="plan",
                resource_id=plan.code,
                request_id=request.headers.get("X-Request-ID"),
            )
            return CheckoutResponse(
                checkout_url=None,
                session_id=None,
                plan_code=plan.code,
                subscription_id=modified["subscription_id"],
                action=modified["action"],
            )

    session = stripe_billing.create_checkout_session(
        tenant_id=auth.tenant_id,
        tenant_slug=tenant.slug,
        plan_code=plan.code,
        stripe_price_id=plan.stripe_price_id,
        customer_email=payload.customer_email,
        existing_customer_id=sub.stripe_customer_id,
    )

    record_audit(
        db,
        tenant_id=auth.tenant_id,
        actor_type="service_key",
        actor_id=auth.key_id or auth.key_prefix,
        action="billing.checkout_create",
        outcome="success",
        resource_type="plan",
        resource_id=plan.code,
        request_id=request.headers.get("X-Request-ID"),
    )

    return CheckoutResponse(
        checkout_url=session["checkout_url"],
        session_id=session["session_id"],
        plan_code=plan.code,
        action="checkout",
    )


@router.post("/billing/webhook")
async def stripe_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    """Stripe webhook ingress — durable inbox, then async process.

    Signature is verified synchronously (400 on failure). The verified event is
    committed to ``stripe_webhook_inbox`` before HTTP 200 so a process restart
    cannot lose the payload. BackgroundTasks then drains the inbox row.
    """
    body, signature = await stripe_billing.read_webhook_payload(request)
    event = stripe_billing.construct_webhook_event(body, signature)

    event_id, _created = stripe_billing.persist_webhook_inbox(db, event)
    db.commit()  # durable accept — only then acknowledge Stripe

    background_tasks.add_task(stripe_billing.process_inbox_event, event_id)
    return {"status": "received"}
