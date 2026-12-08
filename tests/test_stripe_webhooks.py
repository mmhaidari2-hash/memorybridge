"""Stripe webhook durable inbox, idempotency, and out-of-order protection."""

import asyncio
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe
from sqlalchemy.exc import IntegrityError

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}
ADMIN_HEADERS = {"X-MemoryBridge-Admin-Key": ADMIN_API_KEY}

os.environ.setdefault("SERVICE_API_KEYS", SERVICE_API_KEY)
os.environ.setdefault("ADMIN_API_KEY", ADMIN_API_KEY)

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.stripe_billing import clear_stripe_validation_cache
from app.database import Base, get_db, set_session_factory
from app.models import AuditEvent, Plan, StripeWebhookEvent, StripeWebhookInbox, Tenant, TenantSubscription, ServiceApiKey
from app.rate_limit import rate_limiter
from app import stripe_billing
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
        json={"name": "Stripe Co", "slug": "stripe-co"},
        headers=ADMIN_HEADERS,
    )
    assert created.status_code == 201
    return created.json()["id"]


def test_checkout_completed_alone_does_not_activate_plan():
    """Regression: checkout.session.completed must NEVER grant entitlement.

    The checkout only proves the customer finished the Stripe Checkout
    flow. The plan becomes active only when Stripe reports the
    subscription itself as active (customer.subscription.created here).
    The checkout is still recorded (audit row) and deduplicated, and a
    duplicate subscription event must not double-apply.
    """
    reset_database()
    tenant_id = _seed_tenant()

    checkout_event = {
        "id": "evt_test_checkout_1",
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "cs_test_1",
                "customer": "cus_test_1",
                "subscription": "sub_test_1",
                "client_reference_id": tenant_id,
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }

    first = stripe_billing.process_stripe_event(checkout_event)
    assert first["duplicate"] is False
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "free"
        # Hardening PR-A: the checkout links its Stripe ids immediately
        # (so the double-charge guard engages), but grants no
        # entitlement — plan stays free, watermark untouched.
        assert sub.stripe_subscription_id == "sub_test_1"
        assert sub.stripe_customer_id == "cus_test_1"
        assert sub.last_stripe_event_ts == 0
        assert (
            db.query(AuditEvent)
            .filter(
                AuditEvent.tenant_id == tenant_id,
                AuditEvent.action == "billing.checkout_completed",
            )
            .count()
            == 1
        )

    # The subscription event is what grants entitlement.
    created_event = {
        "id": "evt_test_sub_created_1",
        "type": "customer.subscription.created",
        "created": 1_700_000_200,
        "data": {
            "object": {
                "id": "sub_test_1",
                "customer": "cus_test_1",
                "status": "active",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    created = stripe_billing.process_stripe_event(created_event)
    assert created["duplicate"] is False
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "starter"
        assert sub.status == "active"
        assert sub.stripe_subscription_id == "sub_test_1"
        assert sub.last_stripe_event_ts == 1_700_000_200

    # Duplicate deliveries change nothing.
    second = stripe_billing.process_stripe_event(checkout_event)
    assert second["duplicate"] is True
    third = stripe_billing.process_stripe_event(created_event)
    assert third["duplicate"] is True
    with TestingSessionLocal() as db:
        assert db.query(StripeWebhookEvent).filter(StripeWebhookEvent.id == "evt_test_checkout_1").count() == 1
        assert db.query(StripeWebhookEvent).filter(StripeWebhookEvent.id == "evt_test_sub_created_1").count() == 1
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "starter"
        assert sub.status == "active"
        assert sub.last_stripe_event_ts == 1_700_000_200


def test_failed_event_processing_does_not_persist_claim_so_redelivery_works():
    """The event claim must commit atomically with the handler's effects.

    Regression (B9-3): apply_subscription_snapshot used to reach
    get_plan_by_code -> ensure_plans(commit=True), committing the
    _claim_event row mid-event. If a later handler step raised, the claim
    survived, Stripe's redelivery was discarded as a duplicate, and the
    subscription state was left partially applied forever.
    """
    reset_database()
    tenant_id = _seed_tenant()
    # Drain the async audit writer first: on SQLite/StaticPool every
    # session shares one connection, so a stray audit commit landing
    # mid-event would persist the claim for an unrelated reason and make
    # this test meaningless. On Postgres sessions are isolated and this
    # is a no-op safeguard.
    from app.audit import flush_audit

    assert flush_audit(timeout=5)

    created_event = {
        "id": "evt_test_atomic_1",
        "type": "customer.subscription.created",
        "created": 1_700_000_300,
        "data": {
            "object": {
                "id": "sub_atomic_1",
                "customer": "cus_atomic_1",
                "status": "active",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }

    real_record_audit = stripe_billing.record_audit
    calls = {"n": 0}

    def flaky_record_audit(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated failure after snapshot applied")
        return real_record_audit(*args, **kwargs)

    with patch.object(stripe_billing, "record_audit", flaky_record_audit):
        with pytest.raises(RuntimeError):
            stripe_billing.process_stripe_event(created_event)

    # The claim must NOT have persisted: no event row, plan still free.
    with TestingSessionLocal() as db:
        assert (
            db.query(StripeWebhookEvent)
            .filter(StripeWebhookEvent.id == "evt_test_atomic_1")
            .count()
            == 0
        )
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "free"

    # Stripe redelivers: the event processes fully this time.
    result = stripe_billing.process_stripe_event(created_event)
    assert result["duplicate"] is False
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "starter"
        assert sub.status == "active"
        assert sub.stripe_subscription_id == "sub_atomic_1"
        assert (
            db.query(StripeWebhookEvent)
            .filter(StripeWebhookEvent.id == "evt_test_atomic_1")
            .count()
            == 1
        )


def test_subscription_deleted_and_payment_failed_states():
    reset_database()
    tenant_id = _seed_tenant()

    stripe_billing.process_stripe_event(
        {
            "id": "evt_activate",
            "type": "customer.subscription.created",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "sub_2",
                    "customer": "cus_2",
                    "status": "active",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "growth"},
                }
            },
        },
    )

    stripe_billing.process_stripe_event(
        {
            "id": "evt_fail",
            "type": "invoice.payment_failed",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "in_fail",
                    "customer": "cus_2",
                    "subscription": "sub_2",
                    "metadata": {"tenant_id": tenant_id},
                }
            },
        },
    )
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        assert sub.status == "past_due"
        assert sub.last_stripe_event_ts == 1_700_000_300

    stripe_billing.process_stripe_event(
        {
            "id": "evt_del",
            "type": "customer.subscription.deleted",
            "created": 1_700_000_400,
            "data": {
                "object": {
                    "id": "sub_2",
                    "customer": "cus_2",
                    "metadata": {"tenant_id": tenant_id},
                }
            },
        },
    )
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "free"
        assert sub.status == "canceled"
        assert sub.last_stripe_event_ts == 1_700_000_400


def test_stale_out_of_order_event_discarded():
    reset_database()
    tenant_id = _seed_tenant()

    stripe_billing.process_stripe_event(
        {
            "id": "evt_newer",
            "type": "customer.subscription.updated",
            "created": 1_700_000_500,
            "data": {
                "object": {
                    "id": "sub_oo",
                    "customer": "cus_oo",
                    "status": "active",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
                }
            },
        },
    )
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "starter"
        assert sub.status == "active"
        assert sub.last_stripe_event_ts == 1_700_000_500

    stripe_billing.process_stripe_event(
        {
            "id": "evt_stale",
            "type": "invoice.payment_failed",
            "created": 1_700_000_100,
            "data": {
                "object": {
                    "id": "in_stale",
                    "customer": "cus_oo",
                    "subscription": "sub_oo",
                    "metadata": {"tenant_id": tenant_id},
                }
            },
        },
    )
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "starter"
        assert sub.status == "active"
        assert sub.last_stripe_event_ts == 1_700_000_500


def test_webhook_rejects_missing_signature():
    reset_database()
    response = client.post("/v1/billing/webhook", content=b"{}")
    assert response.status_code == 400


def test_webhook_persists_inbox_then_processes():
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_async_1",
        "type": "checkout.session.completed",
        "created": 1_700_000_600,
        "data": {
            "object": {
                "id": "cs_async",
                "customer": "cus_async",
                "subscription": "sub_async",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }

    with patch.object(stripe_billing, "read_webhook_payload", return_value=(b"{}", "sig")):
        with patch.object(stripe_billing, "construct_webhook_event", return_value=event):
            response = client.post(
                "/v1/billing/webhook",
                content=b"{}",
                headers={"Stripe-Signature": "sig"},
            )

    assert response.status_code == 200
    assert response.json() == {"status": "received"}
    with TestingSessionLocal() as db:
        inbox = db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == "evt_async_1").one()
        assert inbox.status == "processed"
        assert inbox.event_type == "checkout.session.completed"
        # Checkout alone grants nothing: the plan stays free and the
        # watermark is untouched. Hardening PR-A: the Stripe ids ARE
        # linked immediately so a second checkout cannot double-charge.
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "free"
        assert sub.stripe_subscription_id == "sub_async"
        assert sub.stripe_customer_id == "cus_async"
        assert sub.last_stripe_event_ts == 0


def test_webhook_duplicate_delivery_still_returns_200():
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_dup_inbox",
        "type": "checkout.session.completed",
        "created": 1_700_000_700,
        "data": {
            "object": {
                "id": "cs_dup",
                "customer": "cus_dup",
                "subscription": "sub_dup",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }

    with patch.object(stripe_billing, "read_webhook_payload", return_value=(b"{}", "sig")):
        with patch.object(stripe_billing, "construct_webhook_event", return_value=event):
            first = client.post("/v1/billing/webhook", content=b"{}", headers={"Stripe-Signature": "sig"})
            second = client.post("/v1/billing/webhook", content=b"{}", headers={"Stripe-Signature": "sig"})

    assert first.status_code == 200
    assert second.status_code == 200
    with TestingSessionLocal() as db:
        assert db.query(StripeWebhookInbox).filter(StripeWebhookInbox.id == "evt_dup_inbox").count() == 1


def test_create_checkout_session_maps_stripe_error_to_502():
    reset_database()
    with patch.object(stripe_billing, "_configure"):
        with patch("stripe.checkout.Session.create", side_effect=stripe_billing.stripe.error.StripeError("down")):
            try:
                stripe_billing.create_checkout_session(
                    tenant_id="t1",
                    tenant_slug="t1",
                    plan_code="starter",
                    stripe_price_id="price_x",
                    customer_email="a@b.com",
                )
                assert False, "expected HTTPException"
            except HTTPException as exc:
                assert exc.status_code == 502
                assert "Payment gateway temporarily unavailable" in exc.detail


def test_signup_is_atomic_on_key_failure():
    reset_database()
    with patch(
        "routers.billing.hash_service_api_key",
        side_effect=RuntimeError("key hash blew up"),
    ):
        try:
            client.post(
                "/v1/billing/signup",
                json={
                    "company_name": "Boom Co",
                    "slug": "boom-co",
                    "email": "a@boom.co",
                    "plan_code": "free",
                },
            )
            assert False, "expected RuntimeError to propagate in TestClient"
        except RuntimeError as exc:
            assert "key hash blew up" in str(exc)

    with TestingSessionLocal() as db:
        assert db.query(Tenant).filter(Tenant.slug == "boom-co").count() == 0
        assert db.query(ServiceApiKey).count() == 0
        assert db.query(TenantSubscription).count() == 0


# ---------------------------------------------------------------------------
# B9 (Phase B Wave 1): G3 mocked happy-path checkout + invoice.payment_succeeded,
# and G7 webhook error/edge branches. Tests only — no product code changed.
# ---------------------------------------------------------------------------


@pytest.fixture()
def stripe_settings(monkeypatch):
    """Stripe fully configured: secret key + webhook secret + price ids.

    Rebase note (new main 6144b16, B1/M-02b): create_checkout_session now
    calls require_valid_stripe_config(), which verifies the configured
    prices via stripe.Price.retrieve. Mock it to a valid recurring USD
    price (same pattern as test_billing_upgrade.py's stripe_env fixture)
    and clear the validation cache, so the mocked checkout tests exercise
    the checkout path instead of failing closed on a live Price.retrieve
    with the fake key. No assertion is changed — this only satisfies the
    new validation dependency.
    """
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_b9_fake")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test_b9_fake")
    monkeypatch.setenv("STRIPE_PRICE_STARTER", "price_starter_test")
    monkeypatch.setenv("STRIPE_PRICE_GROWTH", "price_growth_test")
    clear_settings_cache()
    clear_stripe_validation_cache()
    fake_price = SimpleNamespace(type="recurring", currency="usd")
    with patch("stripe.Price.retrieve", return_value=fake_price):
        yield
    clear_settings_cache()
    clear_stripe_validation_cache()


def _default_tenant_id() -> str:
    with TestingSessionLocal() as db:
        return db.query(Tenant).filter(Tenant.slug == "default").one().id


def _sub_snapshot(tenant_id: str) -> dict:
    """Plain values (not detached ORM objects) for one tenant's subscription."""
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        return {
            "plan": plan.code,
            "status": sub.status,
            "sub_id": sub.stripe_subscription_id,
            "customer_id": sub.stripe_customer_id,
            "last_ts": sub.last_stripe_event_ts,
            "period_start": sub.current_period_start,
            "period_end": sub.current_period_end,
        }


def _audit_count(tenant_id: str, action: str) -> int:
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.tenant_id == tenant_id, AuditEvent.action == action)
            .count()
        )


def _billing_audit_count(tenant_id: str) -> int:
    """All billing.* audit rows for a tenant (excludes the admin seed row)."""
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(
                AuditEvent.tenant_id == tenant_id,
                AuditEvent.action.like("billing.%"),
            )
            .count()
        )


def _flaky_flush_once(db):
    """Patch db.flush to raise IntegrityError on its first call, then behave normally."""
    orig_flush = db.flush
    state = {"calls": 0}

    def _flush(*args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise IntegrityError("INSERT", {}, Exception("duplicate key value"))
        return orig_flush(*args, **kwargs)

    return patch.object(db, "flush", side_effect=_flush)


# --- G3: mocked happy-path checkout ----------------------------------------


def test_checkout_endpoint_happy_path_returns_url_and_audits(stripe_settings):
    """routers/billing.py:229-252 + stripe_billing.py:94: mocked Session.create.

    No existing customer, so the call carries customer_email (not customer).
    """
    reset_database()
    fake = SimpleNamespace(
        url="https://checkout.stripe.test/pay/cs_test_happy", id="cs_test_happy"
    )
    with patch("stripe.checkout.Session.create", return_value=fake) as create_mock:
        response = client.post(
            "/v1/billing/checkout",
            json={"plan_code": "starter", "customer_email": "buyer@example.com"},
            headers=SERVICE_HEADERS,
        )

    assert response.status_code == 200
    # Rebase note (new main 6144b16, B1/M-01): CheckoutResponse gained
    # "action" and "subscription_id" — a fresh checkout is action
    # "checkout" with no subscription yet. Pin them (tightens, the old
    # three keys are unchanged).
    assert response.json() == {
        "checkout_url": "https://checkout.stripe.test/pay/cs_test_happy",
        "session_id": "cs_test_happy",
        "plan_code": "starter",
        "action": "checkout",
        "subscription_id": None,
    }
    kwargs = create_mock.call_args.kwargs
    assert kwargs["mode"] == "subscription"
    assert kwargs["line_items"] == [{"price": "price_starter_test", "quantity": 1}]
    assert kwargs["customer_email"] == "buyer@example.com"
    assert "customer" not in kwargs
    assert "session_id={CHECKOUT_SESSION_ID}" in kwargs["success_url"]
    tenant_id = _default_tenant_id()
    assert kwargs["client_reference_id"] == tenant_id
    assert kwargs["metadata"] == {
        "tenant_id": tenant_id,
        "tenant_slug": "default",
        "plan_code": "starter",
    }
    assert kwargs["idempotency_key"] is None
    assert _audit_count(tenant_id, "billing.checkout_create") == 1


def test_checkout_endpoint_uses_existing_customer_id(stripe_settings):
    """stripe_billing.py:75: a linked stripe_customer_id wins over customer_email."""
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    tenant_id = _default_tenant_id()
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        sub.stripe_customer_id = "cus_existing_1"
        db.add(sub)
        db.commit()

    fake = SimpleNamespace(
        url="https://checkout.stripe.test/pay/cs_test_existing", id="cs_test_existing"
    )
    with patch("stripe.checkout.Session.create", return_value=fake) as create_mock:
        response = client.post(
            "/v1/billing/checkout",
            json={"plan_code": "growth", "customer_email": "buyer@example.com"},
            headers=SERVICE_HEADERS,
        )

    assert response.status_code == 200
    assert response.json()["session_id"] == "cs_test_existing"
    kwargs = create_mock.call_args.kwargs
    assert kwargs["customer"] == "cus_existing_1"
    assert "customer_email" not in kwargs  # existing_customer_id branch is elif
    assert kwargs["line_items"] == [{"price": "price_growth_test", "quantity": 1}]
    assert _audit_count(tenant_id, "billing.checkout_create") == 1


def test_create_checkout_session_happy_path_returns_url_and_id(stripe_settings):
    """stripe_billing.py:38,94: real _configure + mocked Session.create."""
    reset_database()
    fake = SimpleNamespace(
        url="https://checkout.stripe.test/pay/cs_test_direct", id="cs_test_direct"
    )
    with patch("stripe.checkout.Session.create", return_value=fake) as create_mock:
        result = stripe_billing.create_checkout_session(
            tenant_id="t-direct",
            tenant_slug="direct-co",
            plan_code="starter",
            stripe_price_id="price_starter_test",
            customer_email="a@b.com",
            idempotency_key="idem-direct-1",
        )

    assert result == {
        "checkout_url": "https://checkout.stripe.test/pay/cs_test_direct",
        "session_id": "cs_test_direct",
    }
    assert stripe.api_key == "sk_test_b9_fake"  # _configure applied the key (:38)
    kwargs = create_mock.call_args.kwargs
    assert kwargs["idempotency_key"] == "idem-direct-1"
    assert kwargs["customer_email"] == "a@b.com"


# --- G3: invoice.payment_succeeded ------------------------------------------


def test_invoice_payment_succeeded_activates_plan():
    """stripe_billing.py:404-419 + dispatch :606: snapshot + audit, metadata via
    subscription_details."""
    reset_database()
    tenant_id = _seed_tenant()
    stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_activate",
            "type": "customer.subscription.created",
            "created": 1_700_000_100,
            "data": {
                "object": {
                    "id": "sub_inv",
                    "customer": "cus_inv",
                    "status": "active",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
                }
            },
        },
    )
    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_ok",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "in_ok",
                    "customer": "cus_inv",
                    "subscription": "sub_inv",
                    "subscription_details": {
                        "metadata": {"tenant_id": tenant_id, "plan_code": "starter"}
                    },
                    "period_end": 1_700_002_600,
                }
            },
        },
    )

    assert result == {
        "received": True,
        "duplicate": False,
        "type": "invoice.payment_succeeded",
    }
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "starter"
    assert snap["status"] == "active"
    assert snap["sub_id"] == "sub_inv"
    assert snap["customer_id"] == "cus_inv"
    assert snap["period_end"] == datetime(2023, 11, 14, 22, 56, 40)
    assert snap["last_ts"] == 1_700_000_200
    assert _audit_count(tenant_id, "billing.invoice_payment_succeeded") == 1


def test_invoice_payment_succeeded_reactivates_after_failure():
    """past_due -> active, plan stays growth; top-level metadata fallback and the
    lines[0].period.end fallback for period_end (stripe_billing.py:406,415)."""
    reset_database()
    tenant_id = _seed_tenant()
    stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_re_activate",
            "type": "customer.subscription.created",
            "created": 1_700_000_100,
            "data": {
                "object": {
                    "id": "sub_re",
                    "customer": "cus_re",
                    "status": "active",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "growth"},
                }
            },
        },
    )
    stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_re_fail",
            "type": "invoice.payment_failed",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "in_re_fail",
                    "customer": "cus_re",
                    "subscription": "sub_re",
                    "metadata": {"tenant_id": tenant_id},
                }
            },
        },
    )
    assert _sub_snapshot(tenant_id)["status"] == "past_due"

    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_re_ok",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_300,
            "data": {
                "object": {
                    "id": "in_re_ok",
                    "customer": "cus_re",
                    "subscription": "sub_re",
                    "metadata": {"tenant_id": tenant_id, "plan_code": "growth"},
                    "lines": {"data": [{"period": {"end": 1_700_003_000}}]},
                }
            },
        },
    )
    assert result["duplicate"] is False
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "growth"
    assert snap["status"] == "active"
    assert snap["period_end"] == datetime(2023, 11, 14, 23, 3, 20)
    assert snap["last_ts"] == 1_700_000_300
    assert _audit_count(tenant_id, "billing.invoice_payment_succeeded") == 1
    assert _audit_count(tenant_id, "billing.invoice_payment_failed") == 1


def test_invoice_payment_succeeded_missing_tenant_is_ignored():
    """No tenant in metadata and no matching row: snapshot returns None
    (stripe_billing.py:227-233), nothing is granted, nothing is audited."""
    reset_database()
    tenant_id = _seed_tenant()
    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_ghost",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "in_ghost",
                    "customer": "cus_ghost",
                    "subscription": "sub_ghost",
                    "metadata": {"plan_code": "starter"},
                }
            },
        },
    )
    assert result == {
        "received": True,
        "duplicate": False,
        "type": "invoice.payment_succeeded",
    }
    assert _sub_snapshot(tenant_id)["plan"] == "free"  # seeded tenant untouched
    with TestingSessionLocal() as db:
        assert db.query(TenantSubscription).count() == 1  # only the seeded row
    assert _billing_audit_count(tenant_id) == 0


def test_invoice_payment_succeeded_finds_subscription_by_customer_id():
    """stripe_billing.py:187-193: no tenant id, unknown subscription id — the
    row is found by stripe_customer_id. No plan_code anywhere: plan unchanged."""
    reset_database()
    tenant_id = _seed_tenant()
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        sub.stripe_customer_id = "cus_only"
        db.add(sub)
        db.commit()

    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_cusonly",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "in_cusonly",
                    "customer": "cus_only",
                    "subscription": "sub_cusonly_new",
                    "metadata": {},
                }
            },
        },
    )
    assert result["duplicate"] is False
    snap = _sub_snapshot(tenant_id)
    assert snap["status"] == "active"
    assert snap["sub_id"] == "sub_cusonly_new"
    assert snap["customer_id"] == "cus_only"
    assert snap["plan"] == "free"


def test_invoice_payment_succeeded_ignores_non_string_subscription():
    """stripe_billing.py:412: a non-string subscription value is not stored."""
    reset_database()
    tenant_id = _seed_tenant()
    result = stripe_billing.process_stripe_event(
        {
            "id": "evt_inv_dictsub",
            "type": "invoice.payment_succeeded",
            "created": 1_700_000_200,
            "data": {
                "object": {
                    "id": "in_dictsub",
                    "customer": "cus_dict",
                    "subscription": {"id": "sub_dict"},
                    "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
                }
            },
        },
    )
    assert result["duplicate"] is False
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "starter"
    assert snap["status"] == "active"
    assert snap["sub_id"] is None
    assert snap["customer_id"] == "cus_dict"


# --- G7: _configure / construct_webhook_event -------------------------------


def test_configure_raises_503_without_secret_key(monkeypatch):
    """stripe_billing.py:29-38: billing_not_configured when no secret key."""
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    clear_settings_cache()
    try:
        with pytest.raises(HTTPException) as excinfo:
            stripe_billing._configure()
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail["error"] == "billing_not_configured"
    finally:
        clear_settings_cache()


def test_create_checkout_session_raises_503_without_secret_key(monkeypatch):
    """Same :29-38 branch reached through the public checkout entry point."""
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    clear_settings_cache()
    try:
        with pytest.raises(HTTPException) as excinfo:
            stripe_billing.create_checkout_session(
                tenant_id="t1",
                tenant_slug="t1",
                plan_code="starter",
                stripe_price_id="price_x",
            )
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail["error"] == "billing_not_configured"
    finally:
        clear_settings_cache()


def test_construct_webhook_event_503_without_webhook_secret(monkeypatch):
    """stripe_billing.py:98-100: STRIPE_WEBHOOK_SECRET unset -> 503."""
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    clear_settings_cache()
    try:
        with pytest.raises(HTTPException) as excinfo:
            stripe_billing.construct_webhook_event(b"{}", "sig_test")
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail == "STRIPE_WEBHOOK_SECRET is not configured"
    finally:
        clear_settings_cache()


def test_construct_webhook_event_400_on_bad_signature(stripe_settings):
    """stripe_billing.py:102-109: construct_event raising -> 400."""
    with patch(
        "stripe.Webhook.construct_event", side_effect=Exception("bad signature")
    ):
        with pytest.raises(HTTPException) as excinfo:
            stripe_billing.construct_webhook_event(b'{"id":"evt_bad"}', "sig_bad")
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "Invalid Stripe webhook signature"


def test_construct_webhook_event_returns_verified_event(stripe_settings):
    """stripe_billing.py:102-107 success path: secret + signature forwarded."""
    verified = {"id": "evt_verified", "type": "checkout.session.completed"}
    with patch(
        "stripe.Webhook.construct_event", return_value=verified
    ) as construct_mock:
        event = stripe_billing.construct_webhook_event(b'{"id":"evt_verified"}', "sig_ok")
    assert event is verified
    assert construct_mock.call_args.kwargs["secret"] == "whsec_test_b9_fake"
    assert construct_mock.call_args.kwargs["sig_header"] == "sig_ok"


def test_webhook_route_503_when_webhook_secret_unset(monkeypatch):
    """Route level for :98-100: signature verified synchronously, 503 first."""
    reset_database()
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    clear_settings_cache()
    try:
        with patch.object(
            stripe_billing, "read_webhook_payload", return_value=(b"{}", "sig")
        ):
            response = client.post(
                "/v1/billing/webhook",
                content=b"{}",
                headers={"Stripe-Signature": "sig"},
            )
        assert response.status_code == 503
    finally:
        clear_settings_cache()


def test_webhook_route_400_on_bad_signature(stripe_settings):
    """Route level for :102-109: bad signature -> 400, nothing persisted."""
    reset_database()
    with patch.object(
        stripe_billing, "read_webhook_payload", return_value=(b"{}", "sig_bad")
    ):
        with patch(
            "stripe.Webhook.construct_event", side_effect=Exception("bad signature")
        ):
            response = client.post(
                "/v1/billing/webhook",
                content=b"{}",
                headers={"Stripe-Signature": "sig_bad"},
            )
    assert response.status_code == 400
    with TestingSessionLocal() as db:
        assert db.query(StripeWebhookInbox).count() == 0


def test_webhook_route_400_when_event_has_no_id(stripe_settings):
    """Route level for stripe_billing.py:504: persist with missing id -> 400."""
    reset_database()
    event = {"type": "checkout.session.completed", "data": {"object": {}}}
    with patch.object(
        stripe_billing, "read_webhook_payload", return_value=(b"{}", "sig")
    ):
        with patch.object(
            stripe_billing, "construct_webhook_event", return_value=event
        ):
            response = client.post(
                "/v1/billing/webhook",
                content=b"{}",
                headers={"Stripe-Signature": "sig"},
            )
    assert response.status_code == 400


# --- G7: persist / claim races, process failures, inbox ---------------------


def test_persist_webhook_inbox_missing_event_id_returns_400():
    """stripe_billing.py:503-504: missing or empty event id -> 400."""
    reset_database()
    with TestingSessionLocal() as db:
        with pytest.raises(HTTPException) as excinfo:
            stripe_billing.persist_webhook_inbox(
                db, {"type": "checkout.session.completed"}
            )
        assert excinfo.value.status_code == 400
        assert excinfo.value.detail == "Stripe event missing id"
        with pytest.raises(HTTPException) as excinfo2:
            stripe_billing.persist_webhook_inbox(
                db, {"id": "", "type": "checkout.session.completed"}
            )
        assert excinfo2.value.status_code == 400


def test_claim_event_duplicate_race_returns_false():
    """stripe_billing.py:286-287: IntegrityError on the claim insert -> loser."""
    reset_database()
    with TestingSessionLocal() as db:
        with _flaky_flush_once(db):
            assert (
                stripe_billing._claim_event(
                    db, "evt_race_claim", "checkout.session.completed"
                )
                is False
            )
    # The loser's insert was rolled back: a later clean claim still wins.
    with TestingSessionLocal() as db:
        assert db.query(StripeWebhookEvent).filter(
            StripeWebhookEvent.id == "evt_race_claim"
        ).count() == 0
        assert (
            stripe_billing._claim_event(
                db, "evt_race_claim", "checkout.session.completed"
            )
            is True
        )


def test_persist_webhook_inbox_duplicate_race_returns_not_created():
    """stripe_billing.py:522-523: IntegrityError on the inbox insert -> not created."""
    reset_database()
    with TestingSessionLocal() as db:
        with _flaky_flush_once(db):
            event_id, created = stripe_billing.persist_webhook_inbox(
                db,
                {"id": "evt_race_inbox", "type": "checkout.session.completed"},
            )
        assert event_id == "evt_race_inbox"
        assert created is False
    with TestingSessionLocal() as db:
        assert db.query(StripeWebhookInbox).filter(
            StripeWebhookInbox.id == "evt_race_inbox"
        ).count() == 0


def test_process_stripe_event_exception_rolls_back_and_reraises():
    """stripe_billing.py:473-480: handler raising -> rollback + re-raise.

    The fake handler writes a plan change with plain ORM writes (no
    get_plan_by_code, which would commit mid-event) and then raises, so the
    rollback has real work to undo: the plan must stay free.
    NOTE: the _claim_event row itself is NOT asserted here. The claim is
    inserted inside db.begin_nested() (a SAVEPOINT), and SQLAlchemy documents
    SAVEPOINT as broken with pysqlite without workarounds — on this SQLite
    test setup the savepoint release makes the claim immune to the outer
    rollback, so a failed event stays claimed and a redelivery is treated as
    a duplicate. See REPORT.md (product finding B9-1); on PostgreSQL the
    rollback is correct, but the suite never runs against Postgres.
    """
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_boom",
        "type": "customer.subscription.created",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "sub_boom",
                "customer": "cus_boom",
                "status": "active",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }

    def _write_then_raise(db, subscription, *, event_created=None):
        sub = (
            db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .one()
        )
        starter = db.query(Plan).filter(Plan.code == "starter").one()
        sub.plan_id = starter.id
        sub.status = "active"
        db.add(sub)
        db.flush()
        raise RuntimeError("handler blew up after writing")

    with patch.object(
        stripe_billing, "handle_subscription_updated", side_effect=_write_then_raise
    ):
        with pytest.raises(RuntimeError, match="handler blew up after writing"):
            stripe_billing.process_stripe_event(event)
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "free"  # the handler's write was rolled back
    assert snap["sub_id"] is None


def test_process_inbox_event_missing_returns_missing():
    """stripe_billing.py:538-539: unknown inbox id -> missing, not a crash."""
    reset_database()
    assert stripe_billing.process_inbox_event("evt_does_not_exist") == {
        "received": False,
        "missing": True,
    }


def test_process_inbox_event_failure_marks_failed():
    """stripe_billing.py:553-561: handler raising -> inbox row ends 'failed'."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_inbox_fail",
        "type": "customer.subscription.created",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "sub_inbox_fail",
                "customer": "cus_inbox_fail",
                "status": "active",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    with TestingSessionLocal() as db:
        stripe_billing.persist_webhook_inbox(db, event)
        db.commit()
    with patch.object(
        stripe_billing,
        "handle_subscription_updated",
        side_effect=RuntimeError("handler blew up"),
    ):
        result = stripe_billing.process_inbox_event("evt_inbox_fail")
    assert result == {
        "received": False,
        "status": "failed",
        "event_id": "evt_inbox_fail",
    }
    with TestingSessionLocal() as db:
        inbox = db.query(StripeWebhookInbox).filter(
            StripeWebhookInbox.id == "evt_inbox_fail"
        ).one()
        assert inbox.status == "failed"


# --- G7: checkout-completed with no tenant ----------------------------------


def test_checkout_completed_without_tenant_is_ignored():
    """stripe_billing.py:315-318: no tenant in metadata or client_reference_id
    -> ignored: no audit row, no subscription change."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_no_tenant",
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "cs_no_tenant",
                "customer": "cus_no_tenant",
                "subscription": "sub_no_tenant",
                "metadata": {},
            }
        },
    }
    result = stripe_billing.process_stripe_event(event)
    assert result == {
        "received": True,
        "duplicate": False,
        "type": "checkout.session.completed",
    }
    # Second variant: no metadata key and no client_reference_id at all.
    stripe_billing.process_stripe_event(
        {
            "id": "evt_no_tenant_2",
            "type": "checkout.session.completed",
            "created": 1_700_000_100,
            "data": {"object": {"id": "cs_no_tenant_2"}},
        },
    )
    assert _billing_audit_count(tenant_id) == 0
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "free"
    assert snap["sub_id"] is None
    assert snap["last_ts"] == 0


# --- G7: price / lock / snapshot helpers ------------------------------------


def test_plan_code_from_price_id(stripe_settings):
    """stripe_billing.py:146-150: empty/unknown price -> None, known -> code."""
    reset_database()
    with TestingSessionLocal() as db:
        assert stripe_billing._plan_code_from_price_id(db, None) is None
        assert stripe_billing._plan_code_from_price_id(db, "") is None
        assert stripe_billing._plan_code_from_price_id(db, "price_unknown") is None
        assert (
            stripe_billing._plan_code_from_price_id(db, "price_starter_test")
            == "starter"
        )
        assert (
            stripe_billing._plan_code_from_price_id(db, "price_growth_test")
            == "growth"
        )


def test_price_id_from_subscription():
    """stripe_billing.py:154-160: no items / str price / dict price / empty price."""
    assert stripe_billing._price_id_from_subscription({}) is None
    assert stripe_billing._price_id_from_subscription({"items": {"data": []}}) is None
    assert stripe_billing._price_id_from_subscription({"items": None}) is None
    assert (
        stripe_billing._price_id_from_subscription(
            {"items": {"data": [{"price": "price_str"}]}}
        )
        == "price_str"
    )
    assert (
        stripe_billing._price_id_from_subscription(
            {"items": {"data": [{"price": {"id": "price_dict"}}]}}
        )
        == "price_dict"
    )
    assert (
        stripe_billing._price_id_from_subscription(
            {"items": {"data": [{"price": {}}]}}
        )
        is None
    )
    assert (
        stripe_billing._price_id_from_subscription({"items": {"data": [{}]}})
        is None
    )


def test_subscription_event_resolves_plan_from_price_id(stripe_settings):
    """stripe_billing.py:146-160 via the handler: no plan_code in metadata, the
    plan comes from the subscription item's price id. Also pins the
    period_start write (:257-258)."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_price_resolve",
        "type": "customer.subscription.created",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "sub_price",
                "customer": "cus_price",
                "status": "active",
                "current_period_start": 1_700_000_000,
                "current_period_end": 1_700_002_600,
                "metadata": {"tenant_id": tenant_id},
                "items": {"data": [{"price": {"id": "price_growth_test"}}]},
            }
        },
    }
    result = stripe_billing.process_stripe_event(event)
    assert result["duplicate"] is False
    snap = _sub_snapshot(tenant_id)
    assert snap["plan"] == "growth"
    assert snap["status"] == "active"
    assert snap["sub_id"] == "sub_price"
    assert snap["period_start"] == datetime(2023, 11, 14, 22, 13, 20)
    assert snap["period_end"] == datetime(2023, 11, 14, 22, 56, 40)


def test_lock_subscription_fallbacks():
    """stripe_billing.py:187-193: subscription-id miss -> tenant -> customer."""
    reset_database()
    tenant_id = _seed_tenant()
    with TestingSessionLocal() as db:
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        sub.stripe_customer_id = "cus_lock_1"
        sub.stripe_subscription_id = "sub_lock_1"
        db.add(sub)
        db.commit()

    with TestingSessionLocal() as db:
        assert (
            stripe_billing._lock_subscription(db, stripe_subscription_id="sub_lock_1").tenant_id
            == tenant_id
        )
        assert (
            stripe_billing._lock_subscription(
                db, tenant_id=tenant_id, stripe_subscription_id="sub_unknown"
            ).tenant_id
            == tenant_id
        )
        assert (
            stripe_billing._lock_subscription(
                db,
                stripe_subscription_id="sub_unknown",
                stripe_customer_id="cus_lock_1",
            ).tenant_id
            == tenant_id
        )
        assert stripe_billing._lock_subscription(db, stripe_customer_id="cus_nope") is None
        assert stripe_billing._lock_subscription(db) is None


def test_apply_subscription_snapshot_without_identifiers_returns_none():
    """stripe_billing.py:213-214: no tenant, subscription or customer -> None."""
    reset_database()
    with TestingSessionLocal() as db:
        assert (
            stripe_billing.apply_subscription_snapshot(
                db,
                tenant_id=None,
                stripe_customer_id=None,
                stripe_subscription_id=None,
                plan_code=None,
                status="active",
            )
            is None
        )
        assert db.query(TenantSubscription).count() == 0


def test_apply_subscription_snapshot_row_missing_returns_none():
    """stripe_billing.py:227-233: identifiers given but no row exists -> None."""
    reset_database()
    with TestingSessionLocal() as db:
        assert (
            stripe_billing.apply_subscription_snapshot(
                db,
                tenant_id=None,
                stripe_customer_id="cus_ghost",
                stripe_subscription_id="sub_ghost",
                plan_code=None,
                status="active",
            )
            is None
        )


# --- G7: small pure helpers ---------------------------------------------------


def test_ts_to_dt_invalid_inputs_return_none():
    """stripe_billing.py:123-126: None / unparseable / wrong type -> None."""
    assert stripe_billing._ts_to_dt(None) is None
    assert stripe_billing._ts_to_dt("not-a-timestamp") is None
    assert stripe_billing._ts_to_dt(object()) is None
    assert stripe_billing._ts_to_dt("1700000000") == datetime(2023, 11, 14, 22, 13, 20)
    assert stripe_billing._ts_to_dt(1_700_000_000) == datetime(2023, 11, 14, 22, 13, 20)
    # int(float('inf')) raises OverflowError, not ValueError — must not escape.
    assert stripe_billing._ts_to_dt(float("inf")) is None
    assert stripe_billing._ts_to_dt(float("-inf")) is None
    assert stripe_billing._ts_to_dt(float("nan")) is None


def test_map_stripe_subscription_status():
    """stripe_billing.py:140-142: empty/unknown -> 'active', known map applied."""
    fn = stripe_billing._map_stripe_subscription_status
    assert fn(None) == "active"
    assert fn("") == "active"
    assert fn("not_a_real_status") == "active"
    assert fn("active") == "active"
    assert fn("trialing") == "trialing"
    assert fn("past_due") == "past_due"
    assert fn("unpaid") == "past_due"
    assert fn("canceled") == "canceled"
    assert fn("incomplete") == "past_due"
    assert fn("incomplete_expired") == "canceled"
    assert fn("paused") == "past_due"


def test_event_get_non_dict_branches():
    """stripe_billing.py:569-571: attribute object, get()-only object, neither."""
    ns = SimpleNamespace(id="evt_ns", type="checkout.session.completed")
    assert stripe_billing._event_get(ns, "id") == "evt_ns"
    assert stripe_billing._event_get(ns, "missing") is None
    assert stripe_billing._event_get(ns, "missing", "dflt") == "dflt"

    class GetOnly:
        def get(self, key, default=None):
            return "via-get:" + key

    assert stripe_billing._event_get(GetOnly(), "id") == "via-get:id"
    assert stripe_billing._event_get(object(), "id") is None
    assert stripe_billing._event_get({"id": "evt_dict"}, "id") == "evt_dict"


def test_normalize_event_payload_branches():
    """stripe_billing.py:486-490: to_dict object, dict passthrough, pairs."""
    assert stripe_billing._normalize_event_payload({"id": "evt_d"}) == {"id": "evt_d"}

    class WithToDict:
        def to_dict(self):
            return {"id": "evt_td", "type": "x"}

    assert stripe_billing._normalize_event_payload(WithToDict()) == {
        "id": "evt_td",
        "type": "x",
    }
    assert stripe_billing._normalize_event_payload(
        [("id", "evt_pairs"), ("type", "y")]
    ) == {"id": "evt_pairs", "type": "y"}


# --- G7: _process_stripe_event normalisation / dispatch ----------------------


def test_process_event_with_string_created_is_tolerated():
    """stripe_billing.py:580-582: string event.created is int()-converted."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_created_str",
        "type": "checkout.session.completed",
        "created": "1700000100",
        "data": {
            "object": {
                "id": "cs_str",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    with TestingSessionLocal() as db:
        result = stripe_billing._process_stripe_event(db, event)
    assert result == {
        "received": True,
        "duplicate": False,
        "type": "checkout.session.completed",
    }
    assert _audit_count(tenant_id, "billing.checkout_completed") == 1


def test_process_event_with_unparseable_created_is_tolerated():
    """stripe_billing.py:580-582: unparseable event.created -> None, no crash."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_created_bad",
        "type": "checkout.session.completed",
        "created": "not-a-number",
        "data": {
            "object": {
                "id": "cs_bad_created",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    with TestingSessionLocal() as db:
        result = stripe_billing._process_stripe_event(db, event)
    assert result["duplicate"] is False
    assert _audit_count(tenant_id, "billing.checkout_completed") == 1


def test_process_event_with_object_data_payload():
    """stripe_billing.py:593: data without .get -> payload via getattr(data, 'object')."""
    reset_database()
    tenant_id = _seed_tenant()
    event = SimpleNamespace(
        id="evt_ns_data",
        type="checkout.session.completed",
        created=1_700_000_100,
        data=SimpleNamespace(
            object={
                "id": "cs_ns_data",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        ),
    )
    with TestingSessionLocal() as db:
        result = stripe_billing._process_stripe_event(db, event)
    assert result["duplicate"] is False
    assert _audit_count(tenant_id, "billing.checkout_completed") == 1


def test_process_event_with_to_dict_payload():
    """stripe_billing.py:595: payload with to_dict() is converted."""
    reset_database()
    tenant_id = _seed_tenant()

    class Payload:
        def to_dict(self):
            return {
                "id": "cs_todict",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }

    event = {
        "id": "evt_todict",
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {"object": Payload()},
    }
    with TestingSessionLocal() as db:
        result = stripe_billing._process_stripe_event(db, event)
    assert result["duplicate"] is False
    assert _audit_count(tenant_id, "billing.checkout_completed") == 1


def test_process_event_with_keys_payload():
    """stripe_billing.py:597: non-dict payload with keys() -> dict(payload)."""
    reset_database()
    tenant_id = _seed_tenant()
    inner = {
        "id": "cs_keys",
        "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
    }

    class KeysPayload:
        def keys(self):
            return inner.keys()

        def __getitem__(self, key):
            return inner[key]

    event = {
        "id": "evt_keys",
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {"object": KeysPayload()},
    }
    with TestingSessionLocal() as db:
        result = stripe_billing._process_stripe_event(db, event)
    assert result["duplicate"] is False
    assert _audit_count(tenant_id, "billing.checkout_completed") == 1


def test_process_event_unknown_type_is_ignored():
    """stripe_billing.py:610: unrecognised event type -> received, no effect."""
    reset_database()
    tenant_id = _seed_tenant()
    event = {
        "id": "evt_unknown",
        "type": "customer.subscription.paused",
        "created": 1_700_000_100,
        "data": {
            "object": {"id": "sub_unknown_type", "metadata": {"tenant_id": tenant_id}}
        },
    }
    result = stripe_billing.process_stripe_event(event)
    assert result == {
        "received": True,
        "duplicate": False,
        "type": "customer.subscription.paused",
    }
    assert _sub_snapshot(tenant_id)["plan"] == "free"
    assert _billing_audit_count(tenant_id) == 0


def test_claim_event_empty_id_always_claims():
    """stripe_billing.py:272: an event with no id is never treated as duplicate."""
    reset_database()
    with TestingSessionLocal() as db:
        assert (
            stripe_billing._claim_event(db, "", "checkout.session.completed") is True
        )
    tenant_id = _seed_tenant()
    event = {
        "type": "checkout.session.completed",
        "created": 1_700_000_100,
        "data": {
            "object": {
                "id": "cs_noid",
                "metadata": {"tenant_id": tenant_id, "plan_code": "starter"},
            }
        },
    }
    first = stripe_billing.process_stripe_event(event)
    second = stripe_billing.process_stripe_event(event)
    assert first["duplicate"] is False
    assert second["duplicate"] is False
    assert _audit_count(tenant_id, "billing.checkout_completed") == 2


def test_read_webhook_payload_returns_body_and_signature():
    """stripe_billing.py:117: happy path returns (body, signature)."""
    class FakeRequest:
        headers = {"Stripe-Signature": "sig_test"}

        async def body(self):
            return b'{"id":"evt_1"}'

    body, signature = asyncio.run(stripe_billing.read_webhook_payload(FakeRequest()))
    assert body == b'{"id":"evt_1"}'
    assert signature == "sig_test"


def test_read_webhook_payload_missing_signature_returns_400():
    """stripe_billing.py:115-116: no Stripe-Signature header -> 400."""
    class FakeRequest:
        headers = {}

        async def body(self):
            return b"{}"

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(stripe_billing.read_webhook_payload(FakeRequest()))
    assert excinfo.value.status_code == 400
    assert excinfo.value.detail == "Missing Stripe-Signature header"

