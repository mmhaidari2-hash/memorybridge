"""Stripe checkout + webhook helpers. Optional until STRIPE_SECRET_KEY is set."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import stripe
from fastapi import HTTPException, Request
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.billing import ensure_plans, ensure_subscription, get_plan_by_code
from app.config import get_settings
from app.database import create_session
from app.models import Plan, StripeWebhookEvent, StripeWebhookInbox, Tenant, TenantSubscription, utc_now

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

    # Internal (founder) tenants have no Stripe billing relationship:
    # a snapshot must never change their plan or suspend them, even if
    # an event somehow resolves to their subscription row.
    tenant_row = db.query(Tenant).filter(Tenant.id == sub.tenant_id).first()
    if tenant_row is not None and tenant_row.is_internal:
        logger.info(
            "stripe_snapshot_skipped_internal_tenant tenant_id=%s status=%s",
            sub.tenant_id,
            status,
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


def _stripe_id(value: Any) -> Optional[str]:
    """Normalise a Stripe reference (id string or expanded object) to its id."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        found = value.get("id")
        return found if isinstance(found, str) and found else None
    found = getattr(value, "id", None)
    return found if isinstance(found, str) and found else None


def _link_checkout_stripe_ids(
    db: Session,
    *,
    tenant_id: str,
    stripe_customer_id: Optional[str],
    stripe_subscription_id: Optional[str],
    event_created: Optional[int] = None,
) -> bool:
    """Persist the checkout session's Stripe ids on the subscription row.

    Only the two id columns are touched: plan, status, period and the
    ``last_stripe_event_ts`` watermark stay exactly as they are, so a
    checkout event still grants no entitlement and can never discard
    the subscription event that reconciles it. Linking the ids
    immediately is what makes the double-charge guard in
    ``POST /v1/billing/checkout`` effective: that guard keys off
    ``stripe_subscription_id`` (see ``modify_subscription_in_place``),
    so without the link a second checkout call made before
    ``customer.subscription.created`` arrived could create a second
    subscription.

    A stale checkout (``event_created`` at or before the watermark a
    newer subscription event already set) must not clobber a different
    subscription id that newer event reconciled.
    """
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        logger.warning(
            "stripe_checkout_unknown_tenant tenant_id=%s", tenant_id
        )
        return False
    if not stripe_customer_id and not stripe_subscription_id:
        return True
    ensure_subscription(db, tenant_id, commit=False)
    sub = _lock_subscription(db, tenant_id=tenant_id)
    if sub is None:
        return True
    if stripe_customer_id:
        sub.stripe_customer_id = stripe_customer_id
    if stripe_subscription_id:
        stale = (
            event_created is not None
            and int(event_created) <= int(sub.last_stripe_event_ts or 0)
            and sub.stripe_subscription_id not in (None, stripe_subscription_id)
        )
        if stale:
            logger.info(
                "stripe_checkout_stale_subscription_link tenant_id=%s "
                "stored=%s session=%s event_created=%s last_stripe_event_ts=%s",
                tenant_id,
                sub.stripe_subscription_id,
                stripe_subscription_id,
                event_created,
                sub.last_stripe_event_ts,
            )
        else:
            sub.stripe_subscription_id = stripe_subscription_id
    sub.updated_at = utc_now()
    db.add(sub)
    db.flush()
    return True


def handle_checkout_session_completed(
    db: Session,
    session: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    """Record a completed checkout and link its Stripe ids — no entitlement.

    A checkout only proves the customer finished the Stripe Checkout flow;
    it is not proof of a live subscription. The paid plan becomes active
    only when Stripe reports the subscription itself as active
    (``customer.subscription.created`` / ``updated`` with status ``active``,
    or ``invoice.payment_succeeded`` for the subscription).

    This handler therefore never changes the plan, the subscription
    status, the billing period, or the ``last_stripe_event_ts``
    watermark — a checkout event must not be able to discard the
    subscription event that follows it, which usually carries an
    earlier ``created`` timestamp. It does persist
    ``stripe_customer_id`` / ``stripe_subscription_id`` from the
    session immediately (see ``_link_checkout_stripe_ids``) so the
    checkout endpoint's double-charge guard engages from this moment;
    the later subscription event reconciles plan/status through
    ``apply_subscription_snapshot`` as before.
    """
    metadata = session.get("metadata") or {}
    tenant_id = metadata.get("tenant_id") or session.get("client_reference_id")
    if not tenant_id:
        logger.info(
            "stripe_checkout_ignored_no_tenant session_id=%s", session.get("id")
        )
        return
    tenant_known = _link_checkout_stripe_ids(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=_stripe_id(session.get("customer")),
        stripe_subscription_id=_stripe_id(session.get("subscription")),
        event_created=event_created,
    )
    if not tenant_known:
        # No tenant row to audit against (audit_events.tenant_id is an
        # FK); the warning in _link_checkout_stripe_ids is the trail.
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


# Subscription status used to suspend access after a full refund or a
# chargeback dispute. ``past_due`` is the existing "payment problem"
# state: ``enforce_and_meter`` rejects every metered operation with
# 402 subscription_inactive for any status outside {active, trialing},
# so paid features stop immediately, while the tenant's stored data is
# untouched and a later successful payment snapshot
# (invoice.payment_succeeded / subscription.updated active) restores
# access with the plan linkage intact. ``canceled`` + plan downgrade
# (the subscription.deleted semantics) was rejected here: a dispute
# can be won and a refund does not by itself cancel the Stripe
# subscription, so destroying the plan link would be unrecoverable
# without manual admin work.
SUSPENDED_SUBSCRIPTION_STATUS = "past_due"


def _resolve_charge_customer_id(obj: Dict[str, Any]) -> Optional[str]:
    """Best-effort Stripe customer id for a charge or dispute object.

    Charges carry ``customer`` directly. Disputes carry only a
    ``charge`` reference (an id, or an expanded charge object), so an
    unexpanded dispute needs one ``Charge.retrieve`` round-trip. Any
    failure resolves to None — the caller treats that as an audited
    no-op, never a 500.
    """
    customer_id = _stripe_id(obj.get("customer"))
    if customer_id:
        return customer_id
    charge = obj.get("charge")
    if isinstance(charge, dict):
        return _stripe_id(charge.get("customer"))
    charge_id = _stripe_id(charge)
    if not charge_id:
        return None
    if not get_settings().stripe_secret_key:
        return None
    try:
        _configure()
        retrieved = stripe.Charge.retrieve(charge_id)
    except Exception:
        logger.warning(
            "stripe_dispute_charge_lookup_failed charge_id=%s", charge_id
        )
        return None
    if hasattr(retrieved, "to_dict"):
        retrieved = retrieved.to_dict()
    if isinstance(retrieved, dict):
        return _stripe_id(retrieved.get("customer"))
    return _stripe_id(getattr(retrieved, "customer", None))


def _suspend_subscription_for_charge_event(
    db: Session,
    obj: Dict[str, Any],
    *,
    event_created: Optional[int],
    action: str,
    resource_type: str,
) -> None:
    """Suspend paid access for the tenant behind a charge/dispute event.

    Resolution order: ``metadata.tenant_id`` on the object, then the
    Stripe customer id (``TenantSubscription.stripe_customer_id``).
    An unresolvable event is a logged no-op — webhook processing must
    never 500 on a charge for a customer this deployment does not
    know (an audit row cannot be written either: audit_events.
    tenant_id is an FK to tenants, so the structured warning log is
    the audit trail for unknown customers).
    """
    metadata = obj.get("metadata") or {}
    tenant_id = metadata.get("tenant_id") if isinstance(metadata, dict) else None
    if tenant_id and db.query(Tenant).filter(Tenant.id == tenant_id).first() is None:
        # A metadata tenant this deployment does not know must not reach
        # apply_subscription_snapshot (its ensure_subscription would
        # violate the tenants FK on Postgres); fall back to the
        # customer-id resolution instead.
        logger.warning(
            "stripe_charge_event_unknown_tenant action=%s tenant_id=%s",
            action,
            tenant_id,
        )
        tenant_id = None
    customer_id = _resolve_charge_customer_id(obj)
    applied = apply_subscription_snapshot(
        db,
        tenant_id=tenant_id,
        stripe_customer_id=customer_id,
        stripe_subscription_id=None,
        plan_code=None,
        status=SUSPENDED_SUBSCRIPTION_STATUS,
        event_created=event_created,
    )
    if applied is None:
        logger.warning(
            "stripe_charge_event_unresolved action=%s object_id=%s "
            "tenant_id=%s customer_id=%s",
            action,
            obj.get("id"),
            tenant_id,
            customer_id,
        )
        return
    record_audit(
        db,
        tenant_id=applied.tenant_id,
        actor_type="stripe",
        actor_id=obj.get("id"),
        action=action,
        outcome="success",
        resource_type=resource_type,
        resource_id=obj.get("id"),
    )


def _is_full_refund(charge: Dict[str, Any]) -> bool:
    """True unless the payload proves the refund is only partial.

    Stripe sets ``refunded`` only when the charge is fully refunded
    and reports ``amount_refunded`` cumulatively. Missing amount
    fields fail closed (treated as a full refund): money went back,
    so paid access stops until a newer payment snapshot restores it.
    """
    if charge.get("refunded") is True:
        return True
    amount = charge.get("amount")
    refunded = charge.get("amount_refunded")
    if isinstance(amount, int) and isinstance(refunded, int):
        return refunded >= amount
    return True


def handle_charge_refunded(
    db: Session,
    charge: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    """A full refund suspends paid access; a partial refund only audits.

    ``charge.refunded`` fires for partial refunds too (e.g. a goodwill
    adjustment), and suspending a paying tenant over a partial refund
    would be wrong — so suspension requires a full refund (see
    ``_is_full_refund``). Either way the event is recorded.
    """
    if not _is_full_refund(charge):
        metadata = charge.get("metadata") or {}
        tenant_id = metadata.get("tenant_id") if isinstance(metadata, dict) else None
        customer_id = _resolve_charge_customer_id(charge)
        sub = _lock_subscription(
            db, tenant_id=tenant_id, stripe_customer_id=customer_id
        )
        if sub is None:
            logger.warning(
                "stripe_charge_partially_refunded_unresolved charge_id=%s "
                "tenant_id=%s customer_id=%s",
                charge.get("id"),
                tenant_id,
                customer_id,
            )
            return
        logger.info(
            "stripe_charge_partially_refunded tenant_id=%s charge_id=%s",
            sub.tenant_id,
            charge.get("id"),
        )
        record_audit(
            db,
            tenant_id=sub.tenant_id,
            actor_type="stripe",
            actor_id=charge.get("id"),
            action="billing.charge_partially_refunded",
            outcome="success",
            resource_type="charge",
            resource_id=charge.get("id"),
        )
        return
    _suspend_subscription_for_charge_event(
        db,
        charge,
        event_created=event_created,
        action="billing.charge_refunded",
        resource_type="charge",
    )


def handle_charge_dispute_created(
    db: Session,
    dispute: Dict[str, Any],
    *,
    event_created: Optional[int] = None,
) -> None:
    """A chargeback dispute suspends paid access immediately.

    The disputed funds are clawed back by the card network as soon as
    the dispute opens, so access stops now; if the dispute is later
    won, Stripe's subsequent subscription/invoice events restore the
    snapshot through the normal handlers.
    """
    _suspend_subscription_for_charge_event(
        db,
        dispute,
        event_created=event_created,
        action="billing.charge_dispute_created",
        resource_type="dispute",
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

    now = utc_now()
    try:
        with db.begin_nested():
            db.add(
                StripeWebhookInbox(
                    id=event_id,
                    event_type=event_type,
                    payload=json.dumps(payload),
                    status="pending",
                    attempts=0,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
    except IntegrityError:
        return event_id, False
    return event_id, True


# --- Durable inbox recovery sweeper ---------------------------------------
#
# The webhook route persists every verified event to stripe_webhook_inbox
# and schedules process_inbox_event as a BackgroundTask. That covers the
# happy path, but a process restart between the durable commit and the
# background task (or a transient handler failure) used to strand the
# row in pending/failed forever — the subscription upgrade silently
# never happened. The sweeper below is the recovery loop: it re-runs
# stuck rows through the exact same process_inbox_event path, with
# bounded attempts and exponential backoff. Reprocessing is safe:
# _claim_event deduplicates by Stripe event id inside
# _process_stripe_event, so an event whose effects already committed
# is a no-op on replay.

INBOX_MAX_ATTEMPTS = 10
# A pending row younger than this is assumed to still have its
# BackgroundTask in flight; the sweeper only adopts it after the grace.
INBOX_PENDING_MIN_AGE_SECONDS = 10
# A row stuck in "processing" longer than this belongs to a worker
# that died mid-attempt and is adopted again.
INBOX_PROCESSING_STALE_SECONDS = 120
INBOX_SWEEP_INTERVAL_SECONDS = 5.0
INBOX_SWEEP_BATCH_LIMIT = 50
_INBOX_BACKOFF_BASE_SECONDS = 5
_INBOX_BACKOFF_MAX_SECONDS = 300


def _inbox_backoff_seconds(attempts: int) -> int:
    """Delay before the next retry after ``attempts`` failed attempts.

    10s, 20s, 40s, 80s, 160s, then capped at 300s — fast enough that a
    transient outage heals within minutes, slow enough that a poison
    event cannot hot-loop the database.
    """
    if attempts <= 0:
        return 0
    return min(
        _INBOX_BACKOFF_MAX_SECONDS,
        _INBOX_BACKOFF_BASE_SECONDS * (2**attempts),
    )


def _claim_inbox_row(db: Session, event_id: str) -> bool:
    """Atomically claim one inbox row for a processing attempt.

    A single conditional UPDATE flips the row to ``processing`` and
    increments ``attempts`` only while it is still claimable
    (pending/failed, or processing-but-stale, with attempts left).
    The UPDATE is atomic on both backends — Postgres row-locks the
    row, SQLite serializes writers — so two workers racing the same
    row produce exactly one winner (rowcount 1); the loser sees the
    row already in ``processing`` and gets rowcount 0. This replaces
    SELECT ... FOR UPDATE SKIP LOCKED, which SQLite cannot express,
    with equivalent first-claim-wins semantics.
    """
    now = utc_now()
    stale_before = now - timedelta(seconds=INBOX_PROCESSING_STALE_SECONDS)
    result = db.execute(
        update(StripeWebhookInbox)
        .where(
            StripeWebhookInbox.id == event_id,
            StripeWebhookInbox.attempts < INBOX_MAX_ATTEMPTS,
        )
        .where(
            (StripeWebhookInbox.status.in_(("pending", "failed")))
            | (
                (StripeWebhookInbox.status == "processing")
                & (StripeWebhookInbox.updated_at.isnot(None))
                & (StripeWebhookInbox.updated_at <= stale_before)
            )
        )
        .values(
            status="processing",
            attempts=StripeWebhookInbox.attempts + 1,
            updated_at=now,
        )
    )
    db.commit()
    return result.rowcount == 1


def process_inbox_event(event_id: str) -> Dict[str, Any]:
    """Background worker: claim the durable inbox row, process, record outcome.

    Every call that wins the claim counts as one attempt. Success
    marks the row ``processed`` (and clears ``last_error``); failure
    marks it ``failed`` with the error recorded, leaving it for the
    sweeper to retry until ``INBOX_MAX_ATTEMPTS`` is reached. A row
    that is already processed is an idempotent no-op.
    """
    db = create_session()
    try:
        inbox = (
            db.query(StripeWebhookInbox)
            .filter(StripeWebhookInbox.id == event_id)
            .first()
        )
        if inbox is None:
            logger.warning("stripe_inbox_missing event_id=%s", event_id)
            return {"received": False, "missing": True}
        if inbox.status == "processed":
            logger.info("stripe_inbox_already_processed event_id=%s", event_id)
            return {"received": True, "duplicate": True, "status": "processed"}

        if not _claim_inbox_row(db, event_id):
            # Lost the claim race, the row is freshly processing in
            # another worker, or its attempts are exhausted.
            current = (
                db.query(StripeWebhookInbox)
                .filter(StripeWebhookInbox.id == event_id)
                .first()
            )
            if current is not None and current.status == "processed":
                return {"received": True, "duplicate": True, "status": "processed"}
            logger.info(
                "stripe_inbox_not_claimed event_id=%s status=%s attempts=%s",
                event_id,
                current.status if current else None,
                current.attempts if current else None,
            )
            return {
                "received": False,
                "status": current.status if current else "missing",
                "event_id": event_id,
            }

        claimed = (
            db.query(StripeWebhookInbox)
            .filter(StripeWebhookInbox.id == event_id)
            .one()
        )
        payload = claimed.payload
        try:
            event = json.loads(payload)
            result = _process_stripe_event(db, event)
            # _process_stripe_event committed the claim + effects; the
            # inbox status update is a separate durable write. A crash
            # between the two leaves the row in "processing", the
            # sweeper adopts it after the stale window, and the replay
            # is deduplicated by _claim_event.
            db.execute(
                update(StripeWebhookInbox)
                .where(StripeWebhookInbox.id == event_id)
                .values(status="processed", last_error=None, updated_at=utc_now())
            )
            db.commit()
            return result
        except Exception as exc:
            db.rollback()
            logger.exception("stripe_inbox_processing_failed event_id=%s", event_id)
            db.execute(
                update(StripeWebhookInbox)
                .where(StripeWebhookInbox.id == event_id)
                .values(
                    status="failed",
                    last_error=f"{type(exc).__name__}: {exc}"[:2000],
                    updated_at=utc_now(),
                )
            )
            db.commit()
            return {"received": False, "status": "failed", "event_id": event_id}
    finally:
        db.close()


def _inbox_row_due(row: StripeWebhookInbox, now: datetime) -> bool:
    """True when a stuck inbox row is eligible for a sweeper retry now."""
    if row.attempts >= INBOX_MAX_ATTEMPTS:
        return False
    last_touched = row.updated_at or row.created_at
    if row.status == "pending":
        return row.created_at <= now - timedelta(
            seconds=INBOX_PENDING_MIN_AGE_SECONDS
        )
    if row.status == "failed":
        return last_touched + timedelta(
            seconds=_inbox_backoff_seconds(row.attempts)
        ) <= now
    if row.status == "processing":
        return last_touched <= now - timedelta(
            seconds=INBOX_PROCESSING_STALE_SECONDS
        )
    return False


def sweep_inbox_once(db: Optional[Session] = None) -> int:
    """Run one recovery sweep over stuck inbox rows.

    Scans for pending rows older than ``INBOX_PENDING_MIN_AGE_SECONDS``,
    failed rows whose exponential backoff has elapsed (attempts <
    ``INBOX_MAX_ATTEMPTS``), and stale processing rows, then re-runs
    each through ``process_inbox_event`` (which claims atomically, so
    concurrent sweepers/workers cannot double-process). Returns the
    number of rows this sweep recovered (marked ``processed``).
    Exposed for tests and for the background loop below.
    """
    own_session = db is None
    if own_session:
        db = create_session()
    try:
        now = utc_now()
        candidates = (
            db.query(StripeWebhookInbox)
            .filter(
                StripeWebhookInbox.status.in_(("pending", "failed", "processing")),
                StripeWebhookInbox.attempts < INBOX_MAX_ATTEMPTS,
            )
            .order_by(StripeWebhookInbox.created_at.asc())
            .limit(INBOX_SWEEP_BATCH_LIMIT * 4)
            .all()
        )
        due_ids = [row.id for row in candidates if _inbox_row_due(row, now)]
    finally:
        if own_session:
            db.close()

    recovered = 0
    for event_id in due_ids[:INBOX_SWEEP_BATCH_LIMIT]:
        # process_inbox_event reports received=True only when the row
        # ends processed (freshly applied or already-processed replay).
        if process_inbox_event(event_id).get("received"):
            recovered += 1
    if due_ids:
        logger.info(
            "stripe_inbox_sweep due=%s recovered=%s",
            min(len(due_ids), INBOX_SWEEP_BATCH_LIMIT),
            recovered,
        )
    return recovered


_sweeper_lock = threading.Lock()
_sweeper_thread: Optional[threading.Thread] = None
_sweeper_stop: Optional[threading.Event] = None


def _inbox_sweeper_loop(stop: threading.Event) -> None:
    """Sweep on an interval until stopped (audit-writer thread pattern)."""
    while not stop.wait(INBOX_SWEEP_INTERVAL_SECONDS):
        try:
            sweep_inbox_once()
        except Exception:
            logger.exception("stripe_inbox_sweep_failed")


def start_inbox_sweeper() -> None:
    """Start the background recovery sweeper (idempotent)."""
    global _sweeper_thread, _sweeper_stop
    with _sweeper_lock:
        if _sweeper_thread is not None and _sweeper_thread.is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=_inbox_sweeper_loop,
            args=(stop,),
            name="webhook-inbox-sweeper",
            daemon=True,
        )
        thread.start()
        _sweeper_thread = thread
        _sweeper_stop = stop
        logger.info("stripe_inbox_sweeper_started")


def stop_inbox_sweeper(timeout: float = 10.0) -> None:
    """Stop the sweeper and join it within ``timeout`` seconds.

    Safe to call when the sweeper never started. A sweep already in
    flight finishes its current row first (the join waits for it);
    rows it claimed but did not finish stay in ``processing`` and are
    adopted by the next process's sweeper after the stale window.
    """
    global _sweeper_thread, _sweeper_stop
    with _sweeper_lock:
        thread = _sweeper_thread
        stop = _sweeper_stop
        _sweeper_thread = None
        _sweeper_stop = None
    if thread is None or stop is None:
        return
    stop.set()
    thread.join(timeout=timeout)
    logger.info(
        "stripe_inbox_sweeper_stopped joined=%s", not thread.is_alive()
    )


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
    elif event_type == "charge.refunded":
        handle_charge_refunded(db, payload, event_created=event_created)
    elif event_type == "charge.dispute.created":
        handle_charge_dispute_created(db, payload, event_created=event_created)
    else:
        logger.info("stripe_webhook_ignored type=%s event_id=%s", event_type, event_id)

    db.commit()
    return {"received": True, "duplicate": False, "type": event_type}
