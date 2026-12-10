"""Webhook recovery sweeper, checkout id linking, refund/dispute suspension.

Hardening PR-A. The durable inbox already survived restarts; these
tests pin the recovery half: stuck pending/failed rows are re-run by
``sweep_inbox_once`` with bounded attempts and exponential backoff,
``checkout.session.completed`` links its Stripe ids immediately (so
the double-charge guard engages) without granting entitlement, and
``charge.refunded`` / ``charge.dispute.created`` suspend paid access.
"""

import json
import logging
import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}
ADMIN_HEADERS = {"X-MemoryBridge-Admin-Key": ADMIN_API_KEY}

os.environ.setdefault("SERVICE_API_KEYS", SERVICE_API_KEY)
os.environ.setdefault("ADMIN_API_KEY", ADMIN_API_KEY)

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.models import (
    AuditEvent,
    Plan,
    StripeWebhookEvent,
    StripeWebhookInbox,
    Tenant,
    TenantSubscription,
    utc_now,
)
from app.rate_limit import rate_limiter
from app import stripe_billing
from app.stripe_billing import clear_stripe_validation_cache
from main import app

clear_settings_cache()
rate_limiter.reset()

engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base.metadata.create_all(bind=engine)
set_session_factory(TestingSessionLocal)


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db
client = TestClient(app)


def reset_database():
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    rate_limiter.reset()
    with TestingSessionLocal() as db:
        ensure_plans(db)


def _seed_tenant() -> str:
    created = client.post(
        "/v1/admin/tenants",
        json={"name": "Sweeper Co", "slug": "sweeper-co"},
        headers=ADMIN_HEADERS,
    )
    assert created.status_code == 201
    return created.json()["id"]


def _sub_snapshot(tenant_id: str) -> dict:
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        return {
            "plan": plan.code,
            "status": sub.status,
            "sub_id": sub.stripe_subscription_id,
            "customer_id": sub.stripe_customer_id,
            "last_ts": sub.last_stripe_event_ts,
        }


def _inbox_snapshot(event_id: str) -> dict:
    with TestingSessionLocal() as db:
        row = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == event_id).one()
        return {
            "status": row.status,
            "attempts": row.attempts,
            "last_error": row.last_error,
            "updated_at": row.updated_at,
        }


def _audit_count(tenant_id: str, action: str) -> int:
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.tenant_id == tenant_id, AuditEvent.action == action)
            .count()
        )


def _subscription_created_event(event_id: str, tenant_id: str, *, created: int = 1_700_000_100) -> dict:
    return {
        "id": event_id,
        "type": "customer.subscription.created",
        "created": created,
        "data": {
            "object": {
                "id": "sub_sweep_1",
                "customer": "cus_sweep_1",
                "status": "active",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }


def _insert_inbox_row(event: dict, *, status: str = "pending", attempts: int = 0, age_seconds: int = 60) -> None:
    stamp = utc_now() - timedelta(seconds=age_seconds)
    with TestingSessionLocal() as db:
        db.add(
            StripeWebhookInbox(
                id=event["id"],
                event_type=event["type"],
                payload=json.dumps(event),
                status=status,
                attempts=attempts,
                created_at=stamp,
                updated_at=stamp,
            )
        )
        db.commit()


def _sweep() -> int:
    with TestingSessionLocal() as db:
        return stripe_billing.sweep_inbox_once(db)


def _activate_starter(tenant_id: str, *, created: int = 1_700_000_100) -> None:
    result = stripe_billing.process_stripe_event(
        _subscription_created_event("evt_sweep_activate", tenant_id, created=created)
    )
    assert result["duplicate"] is False
    assert _sub_snapshot(tenant_id)["plan"] == "starter"


# --- (a) pending recovery ----------------------------------------------------


def test_sweeper_recovers_pending_row_without_http_webhook():
    """A pending inbox row (restart stranded it) upgrades the tenant on sweep."""
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(_subscription_created_event("evt_sweep_pending", tenant_id))

    recovered = _sweep()

    assert recovered == 1
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "starter"
    assert snap["status"] == "active"
    assert snap["sub_id"] == "sub_sweep_1"
    inbox = _inbox_snapshot("evt_sweep_pending")
    assert inbox["status"] == "processed"
    assert inbox["attempts"] == 1
    assert inbox["last_error"] is None
    with TestingSessionLocal() as db:
        assert (
            db.query(StripeWebhookEvent)
            .filter(StripeWebhookEvent.id == "evt_sweep_pending")
            .count()
            == 1
        )


def test_sweeper_ignores_fresh_pending_row():
    """A pending row younger than the grace window may still have its
    BackgroundTask in flight — the sweeper leaves it alone."""
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(
        _subscription_created_event("evt_sweep_fresh", tenant_id), age_seconds=1
    )

    assert _sweep() == 0
    assert _inbox_snapshot("evt_sweep_fresh")["status"] == "pending"
    assert _sub_snapshot(tenant_id)["plan"] == "free"


# --- (b) failed retry with backoff -------------------------------------------


def test_failed_row_retried_after_backoff_and_succeeds():
    """Transient handler failure: attempt 1 fails, the backoff gate holds
    the row back, and once the backoff has elapsed the retry succeeds."""
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(_subscription_created_event("evt_sweep_flaky", tenant_id))

    real_handler = stripe_billing.handle_subscription_updated
    calls = {"n": 0}

    def flaky_handler(db, subscription, *, event_created=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient downstream failure")
        return real_handler(db, subscription, event_created=event_created)

    with patch.object(stripe_billing, "handle_subscription_updated", flaky_handler):
        assert _sweep() == 0
        inbox = _inbox_snapshot("evt_sweep_flaky")
        assert inbox["status"] == "failed"
        assert inbox["attempts"] == 1
        assert "transient downstream failure" in inbox["last_error"]
        assert _sub_snapshot(tenant_id)["plan"] == "free"

        # Backoff for attempt 1 is 10s and has not elapsed: no retry yet.
        assert _sweep() == 0
        assert calls["n"] == 1

        # Simulate the backoff elapsing, then the retry succeeds.
        with TestingSessionLocal() as db:
            row = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == "evt_sweep_flaky").one()
            row.updated_at = utc_now() - timedelta(seconds=60)
            db.add(row)
            db.commit()
        assert _sweep() == 1

    inbox = _inbox_snapshot("evt_sweep_flaky")
    assert inbox["status"] == "processed"
    assert inbox["attempts"] == 2
    assert inbox["last_error"] is None
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "starter"
    assert snap["status"] == "active"


def test_backoff_schedule_grows_and_caps():
    fn = stripe_billing._inbox_backoff_seconds
    assert fn(0) == 0
    assert fn(1) == 10
    assert fn(2) == 20
    assert fn(3) == 40
    assert fn(4) == 80
    assert fn(5) == 160
    assert fn(6) == 300
    assert fn(9) == 300


# --- (c) exhausted rows are not retried --------------------------------------


def test_row_at_max_attempts_is_not_retried():
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(
        _subscription_created_event("evt_sweep_exhausted", tenant_id),
        status="failed",
        attempts=stripe_billing.INBOX_MAX_ATTEMPTS,
        age_seconds=3600,
    )

    with patch.object(stripe_billing, "handle_subscription_updated") as handler:
        assert _sweep() == 0
        handler.assert_not_called()

    inbox = _inbox_snapshot("evt_sweep_exhausted")
    assert inbox["status"] == "failed"
    assert inbox["attempts"] == stripe_billing.INBOX_MAX_ATTEMPTS
    assert _sub_snapshot(tenant_id)["plan"] == "free"
    # Direct processing also refuses an exhausted row.
    result = stripe_billing.process_inbox_event("evt_sweep_exhausted")
    assert result["received"] is False
    assert _inbox_snapshot("evt_sweep_exhausted")["attempts"] == stripe_billing.INBOX_MAX_ATTEMPTS


def test_stale_processing_row_is_adopted():
    """A worker that died mid-attempt leaves 'processing'; the sweeper
    adopts the row once it is stale."""
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(
        _subscription_created_event("evt_sweep_stale", tenant_id),
        status="processing",
        attempts=1,
        age_seconds=600,
    )

    assert _sweep() == 1
    assert _inbox_snapshot("evt_sweep_stale")["status"] == "processed"
    assert _sub_snapshot(tenant_id)["plan"] == "starter"


# --- (g) reprocessing a processed event is a no-op ---------------------------


def test_reprocessing_processed_event_is_noop():
    reset_database()
    tenant_id = _seed_tenant()
    _insert_inbox_row(_subscription_created_event("evt_sweep_done", tenant_id))
    assert _sweep() == 1
    before = _sub_snapshot(tenant_id)

    assert _sweep() == 0
    result = stripe_billing.process_inbox_event("evt_sweep_done")
    assert result == {"received": True, "duplicate": True, "status": "processed"}

    inbox = _inbox_snapshot("evt_sweep_done")
    assert inbox["status"] == "processed"
    assert inbox["attempts"] == 1  # the replay did not burn an attempt
    assert _sub_snapshot(tenant_id) == before
    with TestingSessionLocal() as db:
        assert (
            db.query(StripeWebhookEvent)
            .filter(StripeWebhookEvent.id == "evt_sweep_done")
            .count()
            == 1
        )


# --- (d) checkout links ids; second checkout cannot double-charge ------------


@pytest.fixture()
def stripe_settings(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_sweeper_fake")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_sweeper_fake")
    monkeypatch.setenv("STRIPE_PRICE_STARTER", "price_starter_test")
    monkeypatch.setenv("STRIPE_PRICE_GROWTH", "price_growth_test")
    clear_settings_cache()
    clear_stripe_validation_cache()
    fake_price = SimpleNamespace(type="recurring", currency="usd")
    with patch("stripe.Price.retrieve", return_value=fake_price):
        yield
    clear_settings_cache()
    clear_stripe_validation_cache()


def test_checkout_completed_links_ids_and_second_checkout_reuses_subscription(stripe_settings):
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    with TestingSessionLocal() as db:
        tenant_id = db.query(Tenant).filter(Tenant.slug == "default").one().id

    checkout_event = {
        "id": "evt_sweep_checkout",
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "cs_sweep_1",
                "customer": "cus_sweep_1",
                "subscription": "sub_sweep_1",
                "client_reference_id": tenant_id,
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    result = stripe_billing.process_stripe_event(checkout_event)
    assert result["duplicate"] is False

    snap = _sub_snapshot(tenant_id)
    # Ids linked immediately; entitlement still not granted.
    assert snap["customer_id"] == "cus_sweep_1"
    assert snap["sub_id"] == "sub_sweep_1"
    assert snap["plan"] == "free"
    assert snap["last_ts"] == 0

    # The subscription event reconciles plan/status as before.
    _activate_starter(tenant_id, created=1_700_000_200)
    assert _sub_snapshot(tenant_id)["sub_id"] == "sub_sweep_1"

    # A second checkout POST must reuse the stored subscription
    # (in-place modify / no_change) — never create a second one.
    stripe_sub = {
        "id": "sub_sweep_1",
        "status": "active",
        "customer": "cus_sweep_1",
        "items": {"data": [{"id": "si_sweep_1", "price": {"id": "price_starter_test"}}]},
        "current_period_end": 1_790_000_000,
    }
    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_sub) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = client.post(
            "/v1/billing/checkout",
            json={"plan_code": "starter"},
            headers=SERVICE_HEADERS,
        )

    assert response.status_code == 200
    assert response.json()["action"] == "no_change"
    assert response.json()["subscription_id"] == "sub_sweep_1"
    assert response.json()["checkout_url"] is None
    retrieve.assert_called_once_with("sub_sweep_1")
    modify.assert_not_called()
    session_create.assert_not_called()


def test_checkout_link_does_not_clobber_newer_subscription():
    """Out-of-order delivery: subscription.created lands first, then a
    stale checkout for a different subscription must not relink."""
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id, created=1_700_000_500)

    stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_stale_checkout",
            "type": "checkout.session.completed",
            "created": 1_700_000_100,
            "data": {
                "object": {
                    "id": "cs_stale",
                    "customer": "cus_sweep_1",
                    "subscription": "sub_other",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
                }
            },
        }
    )

    snap = _sub_snapshot(tenant_id)
    assert snap["sub_id"] == "sub_sweep_1"
    assert snap["plan"] == "starter"
    assert snap["last_ts"] == 1_700_000_500


# --- (e) charge.refunded suspends access -------------------------------------


def test_charge_refunded_suspends_paid_access():
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_refund",
            "type": "charge.refunded",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "ch_refund_1",
                    "customer": "cus_sweep_1",
                    "amount": 4900,
                    "amount_refunded": 4900,
                    "refunded": True,
                }
            },
        }
    )

    assert result == {"received": True, "duplicate": False, "type": "charge.refunded"}
    snap = _sub_snapshot(tenant_id)
    assert snap["status"] == "past_due"  # metered ops now 402; data untouched
    assert snap["plan"] == "starter"  # plan linkage kept for recovery
    assert _audit_count(tenant_id, "billing.charge_refunded") == 1

    # A later successful payment restores access through the normal path.
    stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_repay",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_400,
            "data": {
                "object": {
                    "id": "in_repay",
                    "customer": "cus_sweep_1",
                    "subscription": "sub_sweep_1",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
                }
            },
        }
    )
    assert _sub_snapshot(tenant_id)["status"] == "active"


def test_partial_refund_does_not_suspend():
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_partial_refund",
            "type": "charge.refunded",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "ch_partial_1",
                    "customer": "cus_sweep_1",
                    "amount": 4900,
                    "amount_refunded": 500,
                    "refunded": False,
                }
            },
        }
    )

    snap = _sub_snapshot(tenant_id)
    assert snap["status"] == "active"
    assert snap["plan"] == "starter"
    assert _audit_count(tenant_id, "billing.charge_partially_refunded") == 1
    assert _audit_count(tenant_id, "billing.charge_refunded") == 0


def test_refund_for_unknown_customer_is_noop():
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_refund_ghost",
            "type": "charge.refunded",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "ch_ghost",
                    "customer": "cus_nobody",
                    "amount": 4900,
                    "amount_refunded": 4900,
                    "refunded": True,
                }
            },
        }
    )

    assert result["duplicate"] is False
    snap = _sub_snapshot(tenant_id)
    assert snap["status"] == "active"
    assert snap["plan"] == "starter"
    assert _audit_count(tenant_id, "billing.charge_refunded") == 0


# --- (f) charge.dispute.created suspends access ------------------------------


def test_charge_dispute_created_suspends_paid_access(stripe_settings):
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    # A dispute object carries only the charge id; the handler resolves
    # the customer through one Charge.retrieve round-trip.
    with patch(
        "stripe.Charge.retrieve",
        return_value={"id": "ch_disputed_1", "customer": "cus_sweep_1"},
    ) as retrieve:
        result = stripe_billing.process_stripe_event(
            {
                "id": "evt_sweep_dispute",
                "type": "charge.dispute.created",
                "created": 1_700_000_300,
                "data": {
                    "object": {
                        "id": "dp_1",
                        "charge": "ch_disputed_1",
                        "amount": 4900,
                        "reason": "fraudulent",
                        "status": "needs_response",
                    }
                },
            }
        )

    assert result == {
        "received": True,
        "duplicate": False,
        "type": "charge.dispute.created",
    }
    retrieve.assert_called_once_with("ch_disputed_1")
    snap = _sub_snapshot(tenant_id)
    assert snap["status"] == "past_due"
    assert snap["plan"] == "starter"
    assert _audit_count(tenant_id, "billing.charge_dispute_created") == 1


def test_charge_dispute_with_expanded_charge_suspends():
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    stripe_billing.process_stripe_event(
        {
            "id": "evt_sweep_dispute_expanded",
            "type": "charge.dispute.created",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "dp_2",
                    "charge": {"id": "ch_disputed_2", "customer": "cus_sweep_1"},
                    "amount": 4900,
                    "reason": "product_not_received",
                    "status": "needs_response",
                }
            },
        }
    )

    assert _sub_snapshot(tenant_id)["status"] == "past_due"
    assert _audit_count(tenant_id, "billing.charge_dispute_created") == 1


def test_dispute_for_unknown_customer_is_noop(stripe_settings):
    reset_database()
    tenant_id = _seed_tenant()
    _activate_starter(tenant_id)

    with patch(
        "stripe.Charge.retrieve",
        return_value={"id": "ch_ghost", "customer": "cus_nobody"},
    ):
        result = stripe_billing.process_stripe_event(
            {
                "id": "evt_sweep_dispute_ghost",
                "type": "charge.dispute.created",
                "created": 1_700_000_300,
                "data": {
                    "object": {
                        "id": "dp_ghost",
                        "charge": "ch_ghost",
                        "amount": 4900,
                        "reason": "fraudulent",
                        "status": "needs_response",
                    }
                },
            }
        )

    assert result["duplicate"] is False
    assert _sub_snapshot(tenant_id)["status"] == "active"
    assert _audit_count(tenant_id, "billing.charge_dispute_created") == 0


# --- migration 0013 ------------------------------------------------------------


def test_migration_0013_sqlite_round_trip(monkeypatch, tmp_path):
    """Scratch SQLite: upgrade head applies 0013 (attempts/last_error/
    updated_at on stripe_webhook_inbox, existing rows backfilled),
    downgrading past 0013 drops them, upgrade head re-applies them.

    The head assertion reads the chain's current head dynamically
    (same pattern as test_pg_smoke): with 0014 above 0013, pinning
    "0013_webhook_inbox_retry" as the head would be stale, while the
    0013 column/backfill assertions below are what this test owns.
    """
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect, text

    url = f"sqlite:///{tmp_path / 'scratch-0013.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    clear_settings_cache()
    cfg = Config()
    cfg.set_main_option(
        "script_location", str(Path(__file__).resolve().parent.parent / "migrations")
    )
    cfg.set_main_option("sqlalchemy.url", url)
    try:
        command.upgrade(cfg, "0012_provable_memory_receipts")
        scratch = create_engine(url)
        with scratch.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO stripe_webhook_inbox "
                    "(id, event_type, payload, status, created_at) VALUES "
                    "('evt_pre_0013', 'checkout.session.completed', '{}', "
                    "'pending', '2026-12-07 00:00:00')"
                )
            )

        command.upgrade(cfg, "head")
        cols = {c["name"]: c for c in inspect(scratch).get_columns("stripe_webhook_inbox")}
        assert cols["attempts"]["nullable"] is False
        assert "last_error" in cols
        assert "updated_at" in cols
        with scratch.connect() as conn:
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
            row = conn.execute(
                text(
                    "SELECT attempts, updated_at FROM stripe_webhook_inbox "
                    "WHERE id = 'evt_pre_0013'"
                )
            ).one()
        assert version == ScriptDirectory.from_config(cfg).get_current_head()
        assert row.attempts == 0
        assert row.updated_at is not None

        # Downgrade to just below 0013 (later migrations sit above it,
        # so "-1" would no longer reach the 0013 columns).
        command.downgrade(cfg, "0012_provable_memory_receipts")
        remaining = {
            c["name"] for c in inspect(scratch).get_columns("stripe_webhook_inbox")
        }
        assert not ({"attempts", "last_error", "updated_at"} & remaining)

        command.upgrade(cfg, "head")
        cols = {c["name"] for c in inspect(scratch).get_columns("stripe_webhook_inbox")}
        assert {"attempts", "last_error", "updated_at"} <= cols
        scratch.dispose()
    finally:
        clear_settings_cache()


# --- sweeper loop lifecycle ---------------------------------------------------


def test_sweeper_loop_starts_and_stops_cleanly():
    stripe_billing.stop_inbox_sweeper(timeout=1)
    stripe_billing.start_inbox_sweeper()
    try:
        thread = stripe_billing._sweeper_thread
        assert thread is not None and thread.is_alive()
        # Starting twice is a no-op (same thread).
        stripe_billing.start_inbox_sweeper()
        assert stripe_billing._sweeper_thread is thread
    finally:
        stripe_billing.stop_inbox_sweeper(timeout=5)
    assert stripe_billing._sweeper_thread is None


def test_app_lifespan_starts_and_stops_the_sweeper(caplog):
    """Regression: the sweeper must run in production, not only in tests.

    PR #45 shipped ``start_inbox_sweeper`` but nothing in the app called
    it, so the recovery loop never ran outside tests that started it
    directly (the deploy logs showed no ``stripe_inbox_sweeper_started``
    even after the logging fix). Entering the app lifespan must start
    the sweeper and log the started line; leaving must stop it.
    """
    stripe_billing.stop_inbox_sweeper(timeout=1)
    assert stripe_billing._sweeper_thread is None
    with caplog.at_level(logging.INFO, logger="memorybridge.stripe"):
        with TestClient(app) as lifespan_client:
            thread = stripe_billing._sweeper_thread
            assert thread is not None and thread.is_alive()
            assert lifespan_client.get("/health").status_code == 200
        assert stripe_billing._sweeper_thread is None
    messages = [record.getMessage() for record in caplog.records]
    assert "stripe_inbox_sweeper_started" in messages
    assert any(m.startswith("stripe_inbox_sweeper_stopped") for m in messages)
