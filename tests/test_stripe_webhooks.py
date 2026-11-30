"""Stripe webhook durable inbox, idempotency, and out-of-order protection."""

import os
from unittest.mock import patch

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
        assert sub.stripe_subscription_id is None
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
        # subscription row is untouched (no link, no watermark).
        sub = db.query(TenantSubscription).filter(TenantSubscription.tenant_id == tenant_id).one()
        plan = db.query(Plan).filter(Plan.id == sub.plan_id).one()
        assert plan.code == "free"
        assert sub.stripe_subscription_id is None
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
