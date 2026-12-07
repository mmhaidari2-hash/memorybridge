"""Stripe checkout + webhook helpers. Optional until STRIPE_SECRET_KEY is set."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import stripe
from fastapi import HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.billing import ensure_plans, ensure_subscription, get_plan_by_code
from app.config import get_settings
from app.database import create_session
from app.models import Plan, StripeWebhookEvent, StripeWebhookInbox, TenantSubscription, utc_now

logger = logging.getLogger("memorybridge.stripe")


@dataclass(frozen=True)
class StripeConfigStatus:
    """Result of the lazy Stripe configuration check.

    ``enabled`` is True only when a secret key is set AND every
    configured price ID was verified against Stripe (exists, recurring,
    USD). ``configured`` is True when a secret key is set at all.
    ``error`` holds the human-readable reason billing is unavailable
    when Stripe is configured but the check failed; None otherwise.
    """

    enabled: bool
    configured: bool
    error: Optional[str] = None


# Cache of validation results, keyed by the exact config that was
# checked (secret key + both price IDs), so a config change
# revalidates automatically. Successful checks are cached indefinitely
# for that config; failures are cached only briefly so a transient
# Stripe outage does not disable billing forever.
_VALIDATION_FAILURE_TTL_SECONDS = 60.0
_validation_cache: Dict[tuple, tuple[StripeConfigStatus, float]] = {}


def clear_stripe_validation_cache() -> None:
    """Drop cached Stripe validation results (tests / config reload)."""
    _validation_cache.clear()


def _validate_price(price_id: str) -> Optional[str]:
    """Return an error string if the Stripe price is unusable, else None.

    A usable price must exist, be a recurring (subscription) price —
    not one-time — and be priced in USD. Any Stripe failure (unknown
    price ID, key/account mismatch, unreachable API) fails closed.
    """
    try:
        price = stripe.Price.retrieve(price_id)
    except stripe.error.StripeError as exc:
        message = (
            f"Stripe price '{price_id}' could not be verified ({exc}). "
            "Check the price ID and that the Stripe secret key belongs "
            "to the same Stripe account and mode (test/live) as the price."
        )
        logger.error("stripe_config_validation_failed price_id=%s error=%s", price_id, message)
        return message
    except Exception as exc:  # fail closed on unexpected client errors
        message = (
            f"Stripe price '{price_id}' could not be verified ({exc}). "
            "Check the Stripe configuration."
        )
        logger.error("stripe_config_validation_failed price_id=%s error=%s", price_id, message)
        return message
    price_type = getattr(price, "type", None)
    if price_type != "recurring":
        message = (
            f"Stripe price '{price_id}' is a one-time price "
            f"(type={price_type!r}); paid plans need a recurring price."
        )
        logger.error("stripe_config_validation_failed price_id=%s error=%s", price_id, message)
        return message
    currency = getattr(price, "currency", None)
    if currency != "usd":
        message = (
            f"Stripe price '{price_id}' is priced in {currency!r}, not USD; "
            "paid plans are USD-only."
        )
        logger.error("stripe_config_validation_failed price_id=%s error=%s", price_id, message)
        return message
    return None


def _validate_stripe_config_uncached(settings) -> StripeConfigStatus:
    stripe.api_key = settings.stripe_secret_key
    price_ids = [
        price_id
        for price_id in (settings.stripe_price_starter, settings.stripe_price_growth)
        if price_id
    ]
    if not price_ids:
        # Keys set but no prices: card checkout cannot work, so billing
        # is disabled — but this is a configuration gap, not a Stripe
        # failure, so there is no validation error to report.
        return StripeConfigStatus(enabled=False, configured=True)
    for price_id in price_ids:
        error = _validate_price(price_id)
        if error is not None:
            return StripeConfigStatus(enabled=False, configured=True, error=error)
    logger.info("stripe_config_validated price_ids=%s", ",".join(price_ids))
    return StripeConfigStatus(enabled=True, configured=True)


def validate_stripe_config() -> StripeConfigStatus:
    """Lazily validate the Stripe configuration, caching the result.

    No keys at all means billing is disabled (not an error — Stripe is
    optional). With keys set, every configured price ID is verified
    against Stripe; any failure disables billing (fail closed) until
    the config changes or a cached failure expires. No network access
    happens at import time — this runs only when billing is actually
    consulted (``stripe_enabled()``, ``/v1/billing/config``, checkout).
    """
    settings = get_settings()
    if not settings.stripe_secret_key:
        return StripeConfigStatus(enabled=False, configured=False)

    cache_key = (
        settings.stripe_secret_key,
        settings.stripe_price_starter,
        settings.stripe_price_growth,
    )
    cached = _validation_cache.get(cache_key)
    if cached is not None:
        status, checked_at = cached
        if status.enabled or (time.monotonic() - checked_at) < _VALIDATION_FAILURE_TTL_SECONDS:
            return status

    status = _validate_stripe_config_uncached(settings)
    _validation_cache[cache_key] = (status, time.monotonic())
    return status


def stripe_enabled() -> bool:
    """True only when Stripe is configured AND its prices validate.

    Previously this was just ``bool(secret_key)``, so a wrong price ID,
    a one-time price, or a key from the wrong Stripe account/mode was
    silently accepted. Now a configured-but-invalid setup fails closed
    (disabled) — see ``validate_stripe_config``.
    """
    return validate_stripe_config().enabled


def require_valid_stripe_config() -> None:
    """Raise 503 ``billing_not_configured`` if Stripe is configured but invalid.

    Defence in depth for direct ``create_checkout_session`` callers that
    did not go through the ``stripe_enabled()`` gate. Unconfigured
    Stripe (no keys) is not an error here — the caller's own presence
    check reports that case.
    """
    status = validate_stripe_config()
    if status.error is not None:
        raise HTTPException(
            status_code=503,
            detail={"error": "billing_not_configured", "message": status.error},
        )


def _configure() -> None:
    settings = get_settings()
    if not settings.stripe_secret_key:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "billing_not_configured",
                "message": "Stripe is not configured. Ask an admin to assign a paid plan, or set STRIPE_SECRET_KEY.",
            },
        )
    stripe.api_key = settings.stripe_secret_key


def create_checkout_session(
    *,
    tenant_id: str,
    tenant_slug: str,
    plan_code: str,
    stripe_price_id: str,
    customer_email: Optional[str] = None,
    existing_customer_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    _configure()
    # Fail closed: a configured-but-invalid Stripe setup (bad price,
    # one-time/non-USD price, unreachable API) must not reach checkout.
    require_valid_stripe_config()
    settings = get_settings()
    success = settings.billing_success_url or f"{settings.public_base_url}/billing/success"
    cancel = settings.billing_cancel_url or f"{settings.public_base_url}/billing/cancel"

    params: Dict[str, Any] = {
        "mode": "subscription",
        "line_items": [{"price": stripe_price_id, "quantity": 1}],
        "success_url": success + ("&" if "?" in success else "?") + "session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": cancel,
        "client_reference_id": tenant_id,
        "metadata": {
            "tenant_id": tenant_id,
            "tenant_slug": tenant_slug,
            "plan_code": plan_code,
        },
        "subscription_data": {
            "metadata": {
                "tenant_id": tenant_id,
                "plan_code": plan_code,
            }
        },
    }
    if existing_customer_id:
        params["customer"] = existing_customer_id
    elif customer_email:
        params["customer_email"] = customer_email

    try:
        session = stripe.checkout.Session.create(
            **params,
            idempotency_key=idempotency_key,
        )
    except stripe.error.StripeError:
        logger.exception(
            "stripe_checkout_session_failed tenant_id=%s plan_code=%s",
            tenant_id,
            plan_code,
        )
        raise HTTPException(
            status_code=502,
            detail="Payment gateway temporarily unavailable. Please try again later.",
        ) from None
    return {"checkout_url": session.url, "session_id": session.id}


# Subscription statuses whose live subscription can be repriced in place.
# Anything else (canceled / past_due / unpaid / incomplete / ...) cannot be
# modified safely, so the caller falls back to the Checkout Session flow,
# which creates a fresh subscription.
MODIFIABLE_SUBSCRIPTION_STATUSES = frozenset({"active", "trialing"})


def _subscription_item_id(subscription: Dict[str, Any]) -> Optional[str]:
    items = (subscription.get("items") or {}).get("data") or []
    if len(items) != 1:
        return None
    return items[0].get("id")


def modify_subscription_in_place(
    *,
    tenant_id: str,
    tenant_slug: str,
    plan_code: str,
    stripe_price_id: str,
    stripe_subscription_id: str,
) -> Optional[Dict[str, Any]]:
    """Reprice an existing Stripe subscription in place (O-2 policy (a)).

    A tenant with a live subscription is NEVER sent through Checkout again:
    the existing subscription is modified to the new price with proration
    (``proration_behavior="create_prorations"``), so the customer is never
    double-charged monthly.

    Returns ``{"action": "subscription_modified", ...}`` after a successful
    modify, or ``{"action": "no_change", ...}`` when the subscription is
    already on the requested price (no Stripe write is made). Returns
    ``None`` when the stored subscription cannot be modified in place
    (canceled / past_due / ...) — the caller then falls back to the normal
    Checkout Session flow, which creates a fresh subscription.

    Fail-closed cases (HTTPException, no second subscription is created):
    the stored subscription id is stale / missing in Stripe (503
    ``stale_subscription``), the subscription has zero or several items so
    the item to replace is ambiguous (503 ``unexpected_subscription_items``),
    or Stripe is unreachable (502).
    """
    _configure()

    try:
        current = stripe.Subscription.retrieve(stripe_subscription_id)
    except stripe.error.InvalidRequestError as exc:
        if getattr(exc, "code", None) == "resource_missing" or (
            "No such subscription" in str(exc)
        ):
            logger.warning(
                "stripe_subscription_stale tenant_id=%s subscription_id=%s",
                tenant_id,
                stripe_subscription_id,
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "stale_subscription",
                    "message": (
                        "The stored subscription no longer exists in Stripe. "
                        "Ask an admin to re-link billing before changing plan."
                    ),
                },
            ) from None
        logger.exception(
            "stripe_subscription_retrieve_failed tenant_id=%s subscription_id=%s",
            tenant_id,
            stripe_subscription_id,
        )
        raise HTTPException(
            status_code=502,
            detail="Payment gateway temporarily unavailable. Please try again later.",
        ) from None
    except stripe.error.StripeError:
        logger.exception(
            "stripe_subscription_retrieve_failed tenant_id=%s subscription_id=%s",
            tenant_id,
            stripe_subscription_id,
        )
        raise HTTPException(
            status_code=502,
            detail="Payment gateway temporarily unavailable. Please try again later.",
        ) from None

    status = current.get("status")
    if status not in MODIFIABLE_SUBSCRIPTION_STATUSES:
        # Canceled / past_due / unpaid / incomplete: a fresh Checkout is the
        # safe path — modifying a dead subscription cannot revive billing.
        logger.info(
            "stripe_subscription_not_modifiable tenant_id=%s subscription_id=%s status=%s",
            tenant_id,
            stripe_subscription_id,
            status,
        )
        return None

    current_price_id = _price_id_from_subscription(current)
    if current_price_id == stripe_price_id:
        return {
            "action": "no_change",
            "subscription_id": current.get("id") or stripe_subscription_id,
            "status": status,
        }

    item_id = _subscription_item_id(current)
    if not item_id:
        logger.warning(
            "stripe_subscription_unexpected_items tenant_id=%s subscription_id=%s",
            tenant_id,
            stripe_subscription_id,
        )
        raise HTTPException(
            status_code=503,
            detail={
                "error": "unexpected_subscription_items",
                "message": (
                    "The stored subscription does not have exactly one item, "
                    "so it cannot be repriced safely. Ask an admin to fix billing."
                ),
            },
        ) from None

    try:
        updated = stripe.Subscription.modify(
            stripe_subscription_id,
            items=[{"id": item_id, "price": stripe_price_id}],
            proration_behavior="create_prorations",
            metadata={
                "tenant_id": tenant_id,
                "tenant_slug": tenant_slug,
                "plan_code": plan_code,
            },
        )
    except stripe.error.StripeError:
        logger.exception(
            "stripe_subscription_modify_failed tenant_id=%s subscription_id=%s plan_code=%s",
            tenant_id,
            stripe_subscription_id,
            plan_code,
        )
        raise HTTPException(
            status_code=502,
            detail="Payment gateway temporarily unavailable. Please try again later.",
        ) from None

    return {
        "action": "subscription_modified",
        "subscription_id": updated.get("id") or stripe_subscription_id,
        "status": updated.get("status") or status,
        "current_period_end": updated.get("current_period_end"),
    }


def construct_webhook_event(request_body: bytes, signature: str):
    settings = get_settings()
    if not settings.stripe_webhook_secret:
        raise HTTPException(status_code=503, detail="STRIPE_WEBHOOK_SECRET is not configured")
    _configure()
    try:
        return stripe.Webhook.construct_event(
            payload=request_body,
            sig_header=signature,
            secret=settings.stripe_webhook_secret,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature") from exc


async def read_webhook_payload(request: Request) -> tuple[bytes, str]:
    body = await request.body()
    signature = request.headers.get("Stripe-Signature")
    if not signature:
        raise HTTPException(status_code=400, detail="Missing Stripe-Signature header")
    return body, signature


def _ts_to_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _map_stripe_subscription_status(stripe_status: Optional[str]) -> str:
    mapping = {
        "active": "active",
        "trialing": "trialing",
        "past_due": "past_due",
        "unpaid": "past_due",
        "canceled": "canceled",
        "incomplete": "past_due",
        "incomplete_expired": "canceled",
        "paused": "past_due",
    }
    if not stripe_status:
        return "active"
    return mapping.get(stripe_status, "active")


def _plan_code_from_price_id(db: Session, price_id: Optional[str]) -> Optional[str]:
    if not price_id:
        return None
    ensure_plans(db)
    plan = db.query(Plan).filter(Plan.stripe_price_id == price_id).first()
    return plan.code if plan else None


def _price_id_from_subscription(subscription: Dict[str, Any]) -> Optional[str]:
    items = (subscription.get("items") or {}).get("data") or []
    if not items:
        return None
    price = items[0].get("price") or {}
    if isinstance(price, str):
        return price
    return price.get("id")


def _lock_subscription(
    db: Session,
    *,
    tenant_id: Optional[str] = None,
    stripe_subscription_id: Optional[str] = None,
    stripe_customer_id: Optional[str] = None,
) -> Optional[TenantSubscription]:
    query = db.query(TenantSubscription)
    if stripe_subscription_id:
        row = (
            query.filter(TenantSubscription.stripe_subscription_id == stripe_subscription_id)
            .with_for_update()
            .first()
        )
        if row:
            return row
    if tenant_id:
        row = (
            query.filter(TenantSubscription.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if row:
            return row
    if stripe_customer_id:
        return (
            query.filter(TenantSubscription.stripe_customer_id == stripe_customer_id)
            .with_for_update()
            .first()
        )
    return None


def apply_subscription_snapshot(
    db: Session,
    *,
    tenant_id: Optional[str],
    stripe_customer_id: Optional[str],
    stripe_subscription_id: Optional[str],
    plan_code: Optional[str],
    status: str,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
    event_created: Optional[int] = None,
) -> Optional[TenantSubscription]:
    """Idempotently sync TenantSubscription under a row-level lock.

    ``event_created`` is Stripe's ``event.created`` unix timestamp. Events at or
    before ``sub.last_stripe_event_ts`` are discarded (out-of-order / stale).
    """
    if not tenant_id and not stripe_subscription_id and not stripe_customer_id:
        return None

    if tenant_id:
        # Ensure a row exists before locking (first checkout race).
        ensure_subscription(db, tenant_id, plan_code=plan_code or "free", commit=False)

    sub = _lock_subscription(
        db,
        tenant_id=tenant_id,
        stripe_subscription_id=stripe_subscription_id,
        stripe_customer_id=stripe_customer_id,
    )
    if sub is None:
        logger.warning(
            "stripe_subscription_row_missing tenant_id=%s sub=%s customer=%s",
            tenant_id,
            stripe_subscription_id,
            stripe_customer_id,
        )
        return None

    if event_created is not None:
        created_ts = int(event_created)
        if created_ts <= int(sub.last_stripe_event_ts or 0):
            logger.info(
                "stale event discarded tenant_id=%s event_created=%s last_stripe_event_ts=%s",
                sub.tenant_id,
                created_ts,
                sub.last_stripe_event_ts,
            )
            return None

    if plan_code:
        # commit=False: this runs inside webhook event processing, after
        # _claim_event inserted the claim row. A commit here would persist
        # the claim before the handler finishes; if a later step raised,
        # Stripe's redelivery would be discarded as a duplicate and the
        # event's effects would never complete. The claim and the effects
        # must commit atomically at the end of _process_stripe_event.
        plan = get_plan_by_code(db, plan_code, commit=False)
        sub.plan_id = plan.id

    # Idempotent field writes — same values are no-ops for state corruption.
    if status:
        sub.status = status
    if stripe_customer_id:
        sub.stripe_customer_id = stripe_customer_id
    if stripe_subscription_id:
        sub.stripe_subscription_id = stripe_subscription_id
    if period_start is not None:
        sub.current_period_start = period_start
    if period_end is not None:
        sub.current_period_end = period_end
    if event_created is not None:
        sub.last_stripe_event_ts = int(event_created)
    sub.updated_at = utc_now()
    db.add(sub)
    db.flush()
    return sub


def _claim_event(db: Session, event_id: str, event_type: str) -> bool:
    """Return True if this worker should process the event (first claim wins).

    The claim row is only flushed, never committed here: it must commit
    atomically with the handler's effects at the end of
    ``_process_stripe_event``. If processing fails and rolls back, the
    claim disappears with it and Stripe's redelivery is processed instead
    of being discarded as a duplicate.

    No savepoint (``begin_nested``) is used: on SQLite a savepoint release
    with no outer DBAPI transaction commits for real, which would persist
    the claim before the handler runs (B9-1). A plain flush + rollback on
    IntegrityError has the same first-claim-wins semantics on both
    backends; the claim is the first write of event processing, so the
    rollback discards nothing else.
    """
    if not event_id:
        return True
    existing = db.query(StripeWebhookEvent).filter(StripeWebhookEvent.id == event_id).first()
    if existing:
        return False
    db.add(
        StripeWebhookEvent(
            id=event_id,
            event_type=event_type,
            created_at=utc_now(),
        )
    )
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return False
    return True


def handle_checkout_session_completed(
    db: Session,
    session: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    """Acknowledge a completed checkout without granting entitlement.

    A checkout only proves the customer finished the Stripe Checkout flow;
    it is not proof of a live subscription. The paid plan becomes active
    only when Stripe reports the subscription itself as active
    (``customer.subscription.created`` / ``updated`` with status ``active``,
    or ``invoice.payment_succeeded`` for the subscription).

    This handler therefore only records an audit event. It deliberately
    never touches ``TenantSubscription``: no plan change, no status change,
    no ``stripe_subscription_id``/``stripe_customer_id`` link, and no
    ``last_stripe_event_ts`` watermark — a checkout event must not be able
    to discard the subscription event that follows it, which usually
    carries an earlier ``created`` timestamp.
    """
    metadata = session.get("metadata") or {}
    tenant_id = metadata.get("tenant_id") or session.get("client_reference_id")
    if not tenant_id:
        logger.info(
            "stripe_checkout_ignored_no_tenant session_id=%s", session.get("id")
        )
        return
    record_audit(
        db,
        tenant_id=tenant_id,
        actor_type="stripe",
        actor_id=session.get("id"),
        action="billing.checkout_completed",
        outcome="success",
        resource_type="plan",
        resource_id=metadata.get("plan_code") or "starter",
    )


def handle_subscription_updated(
    db: Session,
    subscription: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    metadata = subscription.get("metadata") or {}
    tenant_id = metadata.get("tenant_id")
    plan_code = metadata.get("plan_code") or _plan_code_from_price_id(
        db, _price_id_from_subscription(subscription)
    )
    status = _map_stripe_subscription_status(subscription.get("status"))
    applied = apply_subscription_snapshot(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=subscription.get("customer"),
        stripe_subscription_id=subscription.get("id"),
        plan_code=plan_code,
        status=status,
        period_start=_ts_to_dt(subscription.get("current_period_start")),
        period_end=_ts_to_dt(subscription.get("current_period_end")),
        event_created=event_created,
    )
    if tenant_id and applied is not None:
        record_audit(
            db,
            tenant_id=tenant_id,
            actor_type="stripe",
            actor_id=subscription.get("id"),
            action="billing.subscription_updated",
            outcome="success",
            resource_type="subscription",
            resource_id=status,
        )


def handle_subscription_deleted(
    db: Session,
    subscription: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    metadata = subscription.get("metadata") or {}
    tenant_id = metadata.get("tenant_id")
    applied = apply_subscription_snapshot(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=subscription.get("customer"),
        stripe_subscription_id=subscription.get("id"),
        plan_code="free",
        status="canceled",
        period_end=_ts_to_dt(subscription.get("current_period_end")) or utc_now(),
        event_created=event_created,
    )
    if tenant_id and applied is not None:
        record_audit(
            db,
            tenant_id=tenant_id,
            actor_type="stripe",
            actor_id=subscription.get("id"),
            action="billing.subscription_canceled",
            outcome="success",
            resource_type="plan",
            resource_id="free",
        )


def handle_invoice_payment_succeeded(
    db: Session,
    invoice: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    sub_id = invoice.get("subscription")
    customer_id = invoice.get("customer")
    metadata = invoice.get("subscription_details", {}).get("metadata") or invoice.get("metadata") or {}
    tenant_id = metadata.get("tenant_id")
    applied = apply_subscription_snapshot(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=customer_id,
        stripe_subscription_id=sub_id if isinstance(sub_id, str) else None,
        plan_code=metadata.get("plan_code"),
        status="active",
        period_end=_ts_to_dt(invoice.get("period_end") or invoice.get("lines", {}).get("data", [{}])[0].get("period", {}).get("end")),
        event_created=event_created,
    )
    if tenant_id and applied is not None:
        record_audit(
            db,
            tenant_id=tenant_id,
            actor_type="stripe",
            actor_id=invoice.get("id"),
            action="billing.invoice_payment_succeeded",
            outcome="success",
            resource_type="invoice",
            resource_id=invoice.get("id"),
        )


def handle_invoice_payment_failed(
    db: Session,
    invoice: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    sub_id = invoice.get("subscription")
    customer_id = invoice.get("customer")
    metadata = invoice.get("subscription_details", {}).get("metadata") or invoice.get("metadata") or {}
    tenant_id = metadata.get("tenant_id")
    applied = apply_subscription_snapshot(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=customer_id,
        stripe_subscription_id=sub_id if isinstance(sub_id, str) else None,
        plan_code=metadata.get("plan_code"),
        status="past_due",
        event_created=event_created,
    )
    if tenant_id and applied is not None:
        record_audit(
            db,
            tenant_id=tenant_id,
            actor_type="stripe",
            actor_id=invoice.get("id"),
            action="billing.invoice_payment_failed",
            outcome="failure",
            resource_type="invoice",
            resource_id=invoice.get("id"),
        )


def process_stripe_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a verified Stripe event idempotently in an independent DB session.

    Used by unit tests and by the durable inbox worker. Prefer
    ``process_inbox_event`` for production BackgroundTasks so crashes cannot
    lose unpersisted payloads.
    """
    db = create_session()
    try:
        return _process_stripe_event(db, event)
    except Exception:
        db.rollback()
        logger.exception(
            "stripe_webhook_processing_failed event_id=%s type=%s",
            event.get("id") if isinstance(event, dict) else getattr(event, "id", None),
            event.get("type") if isinstance(event, dict) else getattr(event, "type", None),
        )
        raise
    finally:
        db.close()


def _normalize_event_payload(event: Any) -> Dict[str, Any]:
    if hasattr(event, "to_dict"):
        return event.to_dict()
    if isinstance(event, dict):
        return event
    return dict(event)


def persist_webhook_inbox(db: Session, event: Any) -> tuple[str, bool]:
    """Insert a verified Stripe event into the durable inbox.

    Returns ``(event_id, created)``. Duplicate primary keys are treated as
    already-accepted (idempotent Stripe retries) and return ``created=False``.
    Caller must ``db.commit()`` after a successful insert (``created=True``).
    """
    payload = _normalize_event_payload(event)
    event_id = str(payload.get("id") or "")
    event_type = str(payload.get("type") or "")
    if not event_id:
        raise HTTPException(status_code=400, detail="Stripe event missing id")

    existing = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == event_id).first()
    if existing:
        return event_id, False

    try:
        with db.begin_nested():
            db.add(
                StripeWebhookInbox(
                    id=event_id,
                    event_type=event_type,
                    payload=json.dumps(payload),
                    status="pending",
                    created_at=utc_now(),
                )
            )
            db.flush()
    except IntegrityError:
        return event_id, False
    return event_id, True


def process_inbox_event(event_id: str) -> Dict[str, Any]:
    """Background worker: load durable inbox row, process, mark processed/failed."""
    db = create_session()
    try:
        inbox = (
            db.query(StripeWebhookInbox)
            .filter(StripeWebhookInbox.id == event_id)
            .with_for_update()
            .first()
        )
        if inbox is None:
            logger.warning("stripe_inbox_missing event_id=%s", event_id)
            return {"received": False, "missing": True}
        if inbox.status == "processed":
            logger.info("stripe_inbox_already_processed event_id=%s", event_id)
            return {"received": True, "duplicate": True, "status": "processed"}

        try:
            event = json.loads(inbox.payload)
            result = _process_stripe_event(db, event)
            # Re-load after inner commit so status update is durable.
            inbox = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == event_id).one()
            inbox.status = "processed"
            db.add(inbox)
            db.commit()
            return result
        except Exception:
            db.rollback()
            logger.exception("stripe_inbox_processing_failed event_id=%s", event_id)
            failed = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == event_id).first()
            if failed is not None:
                failed.status = "failed"
                db.add(failed)
                db.commit()
            return {"received": False, "status": "failed", "event_id": event_id}
    finally:
        db.close()


def _event_get(event: Any, key: str, default: Any = None) -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default) if hasattr(event, key) else (
        event.get(key, default) if hasattr(event, "get") else default
    )


def _process_stripe_event(db: Session, event: Any) -> Dict[str, Any]:
    event_id = _event_get(event, "id") or ""
    event_type = _event_get(event, "type") or ""
    event_created = _event_get(event, "created")
    if event_created is not None:
        try:
            event_created = int(event_created)
        except (TypeError, ValueError, OverflowError):
            event_created = None

    if not _claim_event(db, event_id, event_type):
        logger.info("stripe_webhook_duplicate event_id=%s type=%s", event_id, event_type)
        db.commit()
        return {"received": True, "duplicate": True}

    data = _event_get(event, "data") or {}
    if hasattr(data, "get"):
        payload = data.get("object") or {}
    else:
        payload = getattr(data, "object", None) or {}
    if hasattr(payload, "to_dict"):
        payload = payload.to_dict()
    elif not isinstance(payload, dict) and hasattr(payload, "keys"):
        payload = dict(payload)

    if event_type == "checkout.session.completed":
        handle_checkout_session_completed(db, payload, event_created=event_created)
    elif event_type in ("customer.subscription.created", "customer.subscription.updated"):
        handle_subscription_updated(db, payload, event_created=event_created)
    elif event_type == "customer.subscription.deleted":
        handle_subscription_deleted(db, payload, event_created=event_created)
    elif event_type == "invoice.payment_succeeded":
        handle_invoice_payment_succeeded(db, payload, event_created=event_created)
    elif event_type == "invoice.payment_failed":
        handle_invoice_payment_failed(db, payload, event_created=event_created)
    else:
        logger.info("stripe_webhook_ignored type=%s event_id=%s", event_type, event_id)

    db.commit()
    return {"received": True, "duplicate": False, "type": event_type}
