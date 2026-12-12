"""Commercial billing: plans, quotas, usage metering, Stripe checkout."""

from __future__ import annotations

import logging
from calendar import monthrange
from datetime import datetime
from typing import Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import case
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Plan, Tenant, TenantSubscription, UsageCounter, utc_now

logger = logging.getLogger("memorybridge.billing")

# Default catalog — seeded on first use. Prices are USD monthly.
DEFAULT_PLANS = (
    {
        "code": "free",
        "name": "Free",
        "monthly_price_cents": 0,
        "monthly_ops_limit": 1_000,
        "max_memories": 100,
        "is_public": 1,
    },
    {
        "code": "starter",
        "name": "Starter",
        "monthly_price_cents": 4900,
        "monthly_ops_limit": 50_000,
        "max_memories": 10_000,
        "is_public": 1,
    },
    {
        "code": "growth",
        "name": "Growth",
        "monthly_price_cents": 19900,
        "monthly_ops_limit": 500_000,
        "max_memories": 100_000,
        "is_public": 1,
    },
)


def current_period_key(now: Optional[datetime] = None) -> str:
    stamp = now or utc_now()
    return f"{stamp.year:04d}-{stamp.month:02d}"


def period_bounds(period_key: str) -> Tuple[datetime, datetime]:
    year_s, month_s = period_key.split("-")
    year, month = int(year_s), int(month_s)
    start = datetime(year, month, 1)
    last_day = monthrange(year, month)[1]
    end = datetime(year, month, last_day, 23, 59, 59)
    return start, end


def ensure_plans(db: Session, *, commit: bool = True) -> None:
    settings = get_settings()
    try:
        _ensure_plans_body(db, settings=settings, commit=commit)
    except Exception as exc:
        # Drifted prod DBs may be missing the plans table entirely.
        msg = str(exc).lower()
        if "plans" not in msg and "undefinedtable" not in type(exc).__name__.lower():
            raise
        db.rollback()
        logger.warning("ensure_plans_missing_schema_triggering_repair err=%s", exc)
        from scripts.ensure_schema import repair

        repair()
        _ensure_plans_body(db, settings=settings, commit=commit)


def _ensure_plans_body(db: Session, *, settings, commit: bool) -> None:
    for spec in DEFAULT_PLANS:
        existing = db.query(Plan).filter(Plan.code == spec["code"]).first()
        stripe_price = None
        if spec["code"] == "starter":
            stripe_price = settings.stripe_price_starter or None
        elif spec["code"] == "growth":
            stripe_price = settings.stripe_price_growth or None

        if existing:
            if stripe_price and existing.stripe_price_id != stripe_price:
                existing.stripe_price_id = stripe_price
                db.add(existing)
            continue

        db.add(
            Plan(
                code=spec["code"],
                name=spec["name"],
                monthly_price_cents=spec["monthly_price_cents"],
                monthly_ops_limit=spec["monthly_ops_limit"],
                max_memories=spec["max_memories"],
                stripe_price_id=stripe_price,
                is_public=spec["is_public"],
            )
        )
    if commit:
        db.commit()
    else:
        db.flush()


def get_plan_by_code(db: Session, code: str, *, commit: bool = True) -> Plan:
    ensure_plans(db, commit=commit)
    plan = db.query(Plan).filter(Plan.code == code).first()
    if not plan:
        raise HTTPException(status_code=404, detail=f"Unknown plan: {code}")
    return plan


def ensure_subscription(
    db: Session,
    tenant_id: str,
    plan_code: str = "free",
    *,
    commit: bool = True,
) -> TenantSubscription:
    ensure_plans(db, commit=commit)
    sub = (
        db.query(TenantSubscription)
        .filter(TenantSubscription.tenant_id == tenant_id)
        .first()
    )
    if sub:
        return sub

    plan = db.query(Plan).filter(Plan.code == plan_code).first()
    if plan is None:
        raise HTTPException(status_code=404, detail=f"Unknown plan: {plan_code}")

    period_key = current_period_key()
    start, end = period_bounds(period_key)
    sub = TenantSubscription(
        tenant_id=tenant_id,
        plan_id=plan.id,
        status="active",
        current_period_start=start,
        current_period_end=end,
    )
    db.add(sub)
    if commit:
        db.commit()
        db.refresh(sub)
    else:
        db.flush()
    return sub


def assign_plan(
    db: Session,
    tenant_id: str,
    plan_code: str,
    *,
    stripe_customer_id: Optional[str] = None,
    stripe_subscription_id: Optional[str] = None,
    status: str = "active",
) -> TenantSubscription:
    plan = get_plan_by_code(db, plan_code)
    sub = ensure_subscription(db, tenant_id)
    sub.plan_id = plan.id
    sub.status = status
    if stripe_customer_id is not None:
        sub.stripe_customer_id = stripe_customer_id
    if stripe_subscription_id is not None:
        sub.stripe_subscription_id = stripe_subscription_id
    period_key = current_period_key()
    start, end = period_bounds(period_key)
    sub.current_period_start = start
    sub.current_period_end = end
    sub.updated_at = utc_now()
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return sub


def _get_usage(db: Session, tenant_id: str, period_key: str) -> UsageCounter:
    """Load (creating if needed) the monthly usage row for read paths.

    Concurrent first-of-month readers race on the INSERT: two requests
    can both find no row and both try to insert. Like
    ``_get_usage_for_update``, insert inside a savepoint and re-read on
    conflict, so the loser returns the winner's row instead of 500ing
    with ``UniqueViolation: uq_usage_tenant_period``.
    """
    row = (
        db.query(UsageCounter)
        .filter(
            UsageCounter.tenant_id == tenant_id,
            UsageCounter.period_key == period_key,
        )
        .first()
    )
    if row:
        return row
    candidate = UsageCounter(tenant_id=tenant_id, period_key=period_key, ops_count=0)
    try:
        with db.begin_nested():
            db.add(candidate)
            db.flush()
    except IntegrityError:
        # Another worker inserted the same period bucket first — return its row.
        row = (
            db.query(UsageCounter)
            .filter(
                UsageCounter.tenant_id == tenant_id,
                UsageCounter.period_key == period_key,
            )
            .first()
        )
        if row is None:
            raise
        return row
    db.commit()
    db.refresh(candidate)
    return candidate


def _get_usage_for_update(db: Session, tenant_id: str, period_key: str) -> UsageCounter:
    """Load the monthly usage row under a row-level lock.

    Concurrent callers serialize on the same (tenant_id, period_key) row so
    ops_count increments cannot race past the plan quota.
    """

    def _locked() -> UsageCounter | None:
        return (
            db.query(UsageCounter)
            .filter(
                UsageCounter.tenant_id == tenant_id,
                UsageCounter.period_key == period_key,
            )
            .with_for_update()
            .first()
        )

    row = _locked()
    if row:
        return row

    candidate = UsageCounter(tenant_id=tenant_id, period_key=period_key, ops_count=0)
    try:
        with db.begin_nested():
            db.add(candidate)
            db.flush()
    except IntegrityError:
        # Another worker inserted the same period bucket first — lock that row.
        row = _locked()
        if row is None:
            raise
        return row

    locked = _locked()
    return locked if locked is not None else candidate


def _read_memories_count(db: Session, tenant_id: str) -> int:
    """The tenant's O(1) stored-memory counter (migration 0014).

    A column query, not an entity load, so the value always comes
    from the database row — never from a stale identity-mapped
    ``TenantSubscription`` loaded earlier in the transaction. That
    freshness is load-bearing in ``_enforce_and_meter_body``, where
    the read must reflect every increment committed before the
    usage-row lock was acquired.
    """
    value = (
        db.query(TenantSubscription.memories_count)
        .filter(TenantSubscription.tenant_id == tenant_id)
        .scalar()
    )
    return int(value or 0)


def _memory_quota_error(plan: Plan, memory_count: int) -> HTTPException:
    """The memory-cap 402. One construction site so every rejection
    path returns the identical body."""
    return HTTPException(
        status_code=402,
        detail={
            "error": "memory_quota_exceeded",
            "message": "Stored memory quota exceeded. Reading and updating existing memories still works; upgrade your plan to store new memories.",
            "plan_code": plan.code,
            "memories_limit": plan.max_memories,
            "memories_used": memory_count,
            "upgrade": "/v1/billing/checkout",
        },
    )


def decrement_memory_counter(db: Session, tenant_id: str) -> None:
    """Release one stored-memory slot inside the caller's transaction.

    Does NOT commit — the delete path calls this alongside the row
    delete so both land (or roll back) together. The decrement is
    floored at 0 with a CASE expression: Postgres has GREATEST but
    SQLite does not, and one code path must serve both. Callers must
    only invoke this when a memory row was actually deleted.
    """
    db.query(TenantSubscription).filter(
        TenantSubscription.tenant_id == tenant_id
    ).update(
        {
            TenantSubscription.memories_count: case(
                (
                    TenantSubscription.memories_count > 0,
                    TenantSubscription.memories_count - 1,
                ),
                else_=0,
            )
        },
        synchronize_session=False,
    )
    # The bulk UPDATE bypassed the identity map; expire the loaded
    # subscription (if this session has one) so later reads in the
    # same session see the decremented value.
    sub = (
        db.query(TenantSubscription)
        .filter(TenantSubscription.tenant_id == tenant_id)
        .first()
    )
    if sub is not None:
        db.expire(sub, ["memories_count"])


def get_billing_snapshot(db: Session, tenant_id: str) -> dict:
    sub = ensure_subscription(db, tenant_id)
    plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    internal = bool(tenant is not None and tenant.is_internal)
    period_key = current_period_key()
    usage = _get_usage(db, tenant_id, period_key)
    memory_count = _read_memories_count(db, tenant_id)
    ops_remaining = max(0, plan.monthly_ops_limit - usage.ops_count)
    memories_remaining = max(0, plan.max_memories - memory_count)
    return {
        "tenant_id": tenant_id,
        "plan_code": plan.code,
        "plan_name": plan.name,
        "status": sub.status,
        "internal": internal,
        "monthly_price_cents": plan.monthly_price_cents,
        "currency": plan.currency,
        "period_key": period_key,
        "ops_used": usage.ops_count,
        # Internal tenants are uncapped: limits report as null rather
        # than the seeded plan's numbers, which do not bind them.
        "ops_limit": None if internal else plan.monthly_ops_limit,
        "ops_remaining": None if internal else ops_remaining,
        "memories_used": memory_count,
        "memories_limit": None if internal else plan.max_memories,
        "memories_remaining": None if internal else memories_remaining,
        "upgrade_required": (
            False if internal else (ops_remaining == 0 or memories_remaining == 0)
        ),
    }


def enforce_and_meter(db: Session, tenant_id: str, *, creating_memory: bool = False) -> None:
    try:
        _enforce_and_meter_body(db, tenant_id, creating_memory=creating_memory)
    except Exception as exc:
        msg = str(exc).lower()
        name = type(exc).__name__.lower()
        if (
            "undefined" not in name
            and "does not exist" not in msg
            and "no such table" not in msg
            and "no such column" not in msg
        ):
            raise
        db.rollback()
        logger.warning("enforce_and_meter_schema_drift_triggering_repair err=%s", exc)
        from scripts.ensure_schema import repair

        repair()
        _enforce_and_meter_body(db, tenant_id, creating_memory=creating_memory)


def _enforce_and_meter_body(db: Session, tenant_id: str, *, creating_memory: bool = False) -> None:
    """Reserve one billable op inside the caller's open transaction.

    Does NOT commit. Callers must commit after the business write succeeds so a
    failed insert/update cannot burn quota (atomic metering + data mutation).
    Raises HTTP 402 so clients know this is a payment/plan problem, not auth.
    """
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None or tenant.status != "active":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "tenant_not_active",
                "message": "Tenant is not active.",
                "status": None if tenant is None else tenant.status,
            },
        )

    # Internal (founder) tenants bypass plan quota/billing enforcement
    # entirely; metering below still counts usage for visibility. The
    # flag is seed-only (migration), never settable via the public API.
    internal = bool(tenant.is_internal)

    sub = ensure_subscription(db, tenant_id, commit=False)
    if not internal and sub.status not in {"active", "trialing"}:
        raise HTTPException(
            status_code=402,
            detail={
                "error": "subscription_inactive",
                "message": "Subscription is not active. Update billing to continue.",
                "status": sub.status,
            },
        )

    plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
    period_key = current_period_key()
    usage = _get_usage_for_update(db, tenant_id, period_key)

    if not internal and usage.ops_count >= plan.monthly_ops_limit:
        raise HTTPException(
            status_code=402,
            detail={
                "error": "ops_quota_exceeded",
                "message": "Monthly API operation quota exceeded. Upgrade your plan.",
                "plan_code": plan.code,
                "ops_limit": plan.monthly_ops_limit,
                "ops_used": usage.ops_count,
                "upgrade": "/v1/billing/checkout",
            },
        )

    if creating_memory and internal:
        # Internal tenants are not memory-capped; keep the counter
        # accurate with an unguarded increment in this transaction.
        db.query(TenantSubscription).filter(
            TenantSubscription.tenant_id == tenant_id
        ).update(
            {
                TenantSubscription.memories_count: (
                    TenantSubscription.memories_count + 1
                )
            },
            synchronize_session=False,
        )
        db.expire(sub, ["memories_count"])
    elif creating_memory:
        # O(1) counter instead of COUNT(*) over memory_records. The
        # read happens after _get_usage_for_update above took the
        # usage-row FOR UPDATE lock, so concurrent stores for this
        # tenant/period serialize and the value read here includes
        # every increment committed before the lock was acquired.
        memory_count = _read_memories_count(db, tenant_id)
        if memory_count >= plan.max_memories:
            raise _memory_quota_error(plan, memory_count)
        # Reserve the slot with a guarded atomic increment inside
        # this transaction: it commits or rolls back together with
        # the memory insert, so a failed/rejected store never moves
        # the counter. The WHERE clause re-checks the cap at UPDATE
        # time — the one race the usage lock cannot cover is two
        # stores straddling a month boundary (different period rows,
        # different locks); there the subscription row lock taken by
        # this UPDATE serializes them and the loser matches 0 rows.
        updated = (
            db.query(TenantSubscription)
            .filter(
                TenantSubscription.tenant_id == tenant_id,
                TenantSubscription.memories_count < plan.max_memories,
            )
            .update(
                {
                    TenantSubscription.memories_count: (
                        TenantSubscription.memories_count + 1
                    )
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            # Lost the boundary race above: re-read so the 402 body
            # reports the count that actually filled the quota.
            raise _memory_quota_error(
                plan, _read_memories_count(db, tenant_id)
            )
        # The bulk UPDATE bypassed the identity map; expire the
        # loaded subscription so later reads in this session see
        # the incremented value.
        db.expire(sub, ["memories_count"])

    usage.ops_count += 1
    usage.updated_at = utc_now()
    db.add(usage)
    db.flush()
