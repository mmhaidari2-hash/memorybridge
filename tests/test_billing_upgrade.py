"""C-02 / M-01 double-charge: in-place upgrade with proration (O-2 policy (a)).

A tenant with an active Stripe subscription must NEVER be sent through
Checkout again — the existing subscription is modified to the new price
with proration instead of creating a second subscription. The Stripe SDK
is mocked throughout: no real keys, no network.
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}

os.environ.setdefault("SERVICE_API_KEYS", SERVICE_API_KEY)
os.environ.setdefault("ADMIN_API_KEY", ADMIN_API_KEY)

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.models import Plan, TenantSubscription
from app.rate_limit import rate_limiter
from app.stripe_billing import clear_stripe_validation_cache
from main import app

clear_settings_cache()
rate_limiter.reset()

PRICE_STARTER = "price_starter"
PRICE_GROWTH = "price_growth"
SUB_ID = "sub_test_123"
CUSTOMER_ID = "cus_test_123"
ITEM_ID = "si_test_123"

_STRIPE_ENV = {
    "STRIPE_SECRET_KEY": "sk_test_piece_upgrade_no_network",
    "STRIPE_PRICE_STARTER": PRICE_STARTER,
    "STRIPE_PRICE_GROWTH": PRICE_GROWTH,
}


@pytest.fixture(autouse=True)
def stripe_env():
    """Stripe configured (mocked SDK) for every test; fully restored after."""
    old = {key: os.environ.get(key) for key in _STRIPE_ENV}
    os.environ.update(_STRIPE_ENV)
    clear_settings_cache()
    clear_stripe_validation_cache()
    # Assembly note (M-02b): stripe_enabled() now validates the configured
    # prices via stripe.Price.retrieve, so the checkout gate only opens
    # when that call succeeds. Mock it to a valid recurring USD price;
    # the assertions below are unchanged — this only satisfies the new
    # validation dependency, it does not weaken any test.
    fake_price = SimpleNamespace(type="recurring", currency="usd")
    with patch("stripe.Price.retrieve", return_value=fake_price):
        yield
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    clear_settings_cache()
    clear_stripe_validation_cache()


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


def attach_subscription(*, plan_code, status="active", subscription_id=SUB_ID):
    """Give the default tenant a stored Stripe subscription on plan_code."""
    with TestingSessionLocal() as db:
        ensure_plans(db)
        plan = db.query(Plan).filter(Plan.code == plan_code).one()
        sub = db.query(TenantSubscription).first()
        assert sub is not None, "default tenant subscription missing (call /v1/auth/token first)"
        sub.plan_id = plan.id
        sub.status = status
        sub.stripe_customer_id = CUSTOMER_ID
        sub.stripe_subscription_id = subscription_id
        db.add(sub)
        db.commit()


def stripe_subscription_payload(*, status="active", price_id=PRICE_STARTER, items=None):
    if items is None:
        items = [{"id": ITEM_ID, "price": {"id": price_id}}]
    return {
        "id": SUB_ID,
        "status": status,
        "customer": CUSTOMER_ID,
        "items": {"data": items},
        "current_period_end": 1790000000,
    }


def checkout(payload):
    return client.post(
        "/v1/billing/checkout",
        json=payload,
        headers=SERVICE_HEADERS,
    )


def test_upgrade_starter_to_growth_modifies_same_subscription():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter")

    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(price_id=PRICE_STARTER)) as retrieve,
        patch("stripe.Subscription.modify", return_value=stripe_subscription_payload(price_id=PRICE_GROWTH)) as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "subscription_modified"
    assert body["subscription_id"] == SUB_ID
    assert body["plan_code"] == "growth"
    assert body["checkout_url"] is None
    assert body["session_id"] is None

    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_called_once()
    args, kwargs = modify.call_args
    assert args[0] == SUB_ID
    assert kwargs["items"] == [{"id": ITEM_ID, "price": PRICE_GROWTH}]
    assert kwargs["proration_behavior"] == "create_prorations"
    assert kwargs["metadata"]["plan_code"] == "growth"
    assert kwargs["metadata"]["tenant_id"]
    session_create.assert_not_called()


def test_downgrade_growth_to_starter_modifies_same_subscription():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="growth")

    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(price_id=PRICE_GROWTH)) as retrieve,
        patch("stripe.Subscription.modify", return_value=stripe_subscription_payload(price_id=PRICE_STARTER)) as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "starter"})

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "subscription_modified"
    assert body["subscription_id"] == SUB_ID
    assert body["checkout_url"] is None

    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_called_once()
    args, kwargs = modify.call_args
    assert args[0] == SUB_ID
    assert kwargs["items"] == [{"id": ITEM_ID, "price": PRICE_STARTER}]
    assert kwargs["proration_behavior"] == "create_prorations"
    session_create.assert_not_called()


def test_same_plan_checkout_is_noop():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter")

    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(price_id=PRICE_STARTER)) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "starter"})

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "no_change"
    assert body["subscription_id"] == SUB_ID
    assert body["checkout_url"] is None
    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_not_called()
    session_create.assert_not_called()


def test_no_subscription_gets_checkout_session_as_before():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    # Default tenant has a subscription row but no Stripe subscription id.

    fake_session = SimpleNamespace(url="https://checkout.stripe.test/cs_new", id="cs_new")
    with (
        patch("stripe.Subscription.retrieve") as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create", return_value=fake_session) as session_create,
    ):
        response = checkout(
            {"plan_code": "starter", "customer_email": "buyer@example.com"},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["action"] == "checkout"
    assert body["checkout_url"] == "https://checkout.stripe.test/cs_new"
    assert body["session_id"] == "cs_new"
    assert body["plan_code"] == "starter"
    retrieve.assert_not_called()
    modify.assert_not_called()
    session_create.assert_called_once()


def test_canceled_subscription_falls_back_to_checkout():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter")

    fake_session = SimpleNamespace(url="https://checkout.stripe.test/cs_fresh", id="cs_fresh")
    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(status="canceled")) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create", return_value=fake_session) as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 200
    assert response.json()["action"] == "checkout"
    assert response.json()["session_id"] == "cs_fresh"
    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_not_called()
    session_create.assert_called_once()


def test_past_due_subscription_falls_back_to_checkout():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter", status="past_due")

    fake_session = SimpleNamespace(url="https://checkout.stripe.test/cs_retry", id="cs_retry")
    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(status="past_due")) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create", return_value=fake_session) as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 200
    assert response.json()["action"] == "checkout"
    assert response.json()["session_id"] == "cs_retry"
    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_not_called()
    session_create.assert_called_once()


def test_stale_subscription_id_fails_closed_without_second_subscription():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter", subscription_id="sub_stale_999")

    stale_error = stripe.error.InvalidRequestError(
        "No such subscription: 'sub_stale_999'",
        param="id",
        code="resource_missing",
    )
    with (
        patch("stripe.Subscription.retrieve", side_effect=stale_error) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "stale_subscription"
    retrieve.assert_called_once_with("sub_stale_999")
    modify.assert_not_called()
    session_create.assert_not_called()


def test_stripe_retrieve_failure_returns_502_without_second_subscription():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter")

    with (
        patch("stripe.Subscription.retrieve", side_effect=stripe.error.StripeError("boom")) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 502
    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_not_called()
    session_create.assert_not_called()


def test_subscription_with_ambiguous_items_fails_closed():
    reset_database()
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    attach_subscription(plan_code="starter")

    two_items = [
        {"id": "si_one", "price": {"id": PRICE_STARTER}},
        {"id": "si_two", "price": {"id": "price_other"}},
    ]
    with (
        patch("stripe.Subscription.retrieve", return_value=stripe_subscription_payload(items=two_items)) as retrieve,
        patch("stripe.Subscription.modify") as modify,
        patch("stripe.checkout.Session.create") as session_create,
    ):
        response = checkout({"plan_code": "growth"})

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "unexpected_subscription_items"
    retrieve.assert_called_once_with(SUB_ID)
    modify.assert_not_called()
    session_create.assert_not_called()
