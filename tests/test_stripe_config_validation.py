"""M-02b: Stripe config validation fails closed (mocked Stripe, no network).

``stripe_enabled()`` used to be just ``bool(secret_key)``, so a wrong
price ID, a one-time price, a non-USD price, or a key from the wrong
Stripe account/mode was silently accepted. Now the configured price
IDs are verified lazily via ``stripe.Price.retrieve`` (mocked here)
and any failure disables billing with a clear 503
``billing_not_configured`` instead.
"""

import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import stripe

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

from app import stripe_billing
from app.billing import ensure_plans
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.rate_limit import rate_limiter
from main import app

clear_settings_cache()
stripe_billing.clear_stripe_validation_cache()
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


@pytest.fixture(autouse=True)
def _reset_stripe_env(monkeypatch):
    for name in (
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "STRIPE_PRICE_STARTER",
        "STRIPE_PRICE_GROWTH",
    ):
        monkeypatch.delenv(name, raising=False)
    clear_settings_cache()
    stripe_billing.clear_stripe_validation_cache()
    yield
    clear_settings_cache()
    stripe_billing.clear_stripe_validation_cache()


def _set_stripe_env(monkeypatch, *, starter="price_starter_valid", growth="price_growth_valid"):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_validkey000000000000000000")
    if starter is not None:
        monkeypatch.setenv("STRIPE_PRICE_STARTER", starter)
    if growth is not None:
        monkeypatch.setenv("STRIPE_PRICE_GROWTH", growth)
    clear_settings_cache()
    stripe_billing.clear_stripe_validation_cache()


def _fake_price(price_id, *, type="recurring", currency="usd"):
    return SimpleNamespace(id=price_id, type=type, currency=currency)


def _retrieve_side_effect(mapping):
    def _retrieve(price_id):
        result = mapping.get(price_id)
        if isinstance(result, Exception):
            raise result
        return result

    return _retrieve


VALID_PRICES = {
    "price_starter_valid": _fake_price("price_starter_valid"),
    "price_growth_valid": _fake_price("price_growth_valid"),
}


def test_no_keys_billing_disabled_without_stripe_call():
    reset_database()
    with patch("app.stripe_billing.stripe.Price.retrieve") as retrieve:
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is False
        assert status.configured is False
        assert status.error is None
        assert stripe_billing.stripe_enabled() is False
        retrieve.assert_not_called()

    response = client.get("/v1/billing/config")
    assert response.status_code == 200
    assert response.json()["stripe_enabled"] is False


def test_valid_recurring_usd_prices_enable_billing(monkeypatch):
    reset_database()
    _set_stripe_env(monkeypatch)
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(VALID_PRICES),
    ) as retrieve:
        assert stripe_billing.stripe_enabled() is True
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is True
        assert status.configured is True
        assert status.error is None
        # Both configured prices verified, exactly once each ...
        assert retrieve.call_count == 2
        assert {c.args[0] for c in retrieve.call_args_list} == {
            "price_starter_valid",
            "price_growth_valid",
        }
        # ... and the result is cached: no further Stripe calls.
        assert stripe_billing.stripe_enabled() is True
        assert retrieve.call_count == 2

    response = client.get("/v1/billing/config")
    assert response.status_code == 200
    assert response.json()["stripe_enabled"] is True

    # Clearing the cache revalidates on next use.
    stripe_billing.clear_stripe_validation_cache()
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(VALID_PRICES),
    ) as retrieve:
        assert stripe_billing.stripe_enabled() is True
        assert retrieve.call_count == 2


def test_one_time_price_disables_billing(monkeypatch):
    reset_database()
    _set_stripe_env(monkeypatch)
    mapping = {
        "price_starter_valid": _fake_price("price_starter_valid"),
        "price_growth_valid": _fake_price("price_growth_valid", type="one_time"),
    }
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(mapping),
    ):
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is False
        assert status.configured is True
        assert status.error is not None
        assert "price_growth_valid" in status.error
        assert "one-time" in status.error
        assert stripe_billing.stripe_enabled() is False

    response = client.get("/v1/billing/config")
    assert response.json()["stripe_enabled"] is False

    # Paid signup fails closed with a clear billing_not_configured 503,
    # and Stripe Checkout is never reached.
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(mapping),
    ):
        with patch(
            "routers.billing.stripe_billing.create_checkout_session"
        ) as create_checkout:
            signup = client.post(
                "/v1/billing/signup",
                json={
                    "company_name": "One Time Co",
                    "slug": "one-time-co",
                    "email": "a@onetime.co",
                    "plan_code": "starter",
                },
            )
    assert signup.status_code == 503
    detail = signup.json()["detail"]
    assert detail["error"] == "billing_not_configured"
    assert "price_growth_valid" in detail["message"]
    assert "one-time" in detail["message"]
    create_checkout.assert_not_called()


def test_nonexistent_price_disables_billing(monkeypatch):
    reset_database()
    _set_stripe_env(monkeypatch, starter="price_does_not_exist")
    mapping = {
        "price_does_not_exist": stripe.error.InvalidRequestError(
            "No such price: 'price_does_not_exist'", param="id"
        ),
        "price_growth_valid": _fake_price("price_growth_valid"),
    }
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(mapping),
    ):
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is False
        assert status.error is not None
        assert "price_does_not_exist" in status.error

    response = client.get("/v1/billing/config")
    assert response.json()["stripe_enabled"] is False


def test_non_usd_price_disables_billing(monkeypatch):
    reset_database()
    _set_stripe_env(monkeypatch)
    mapping = {
        "price_starter_valid": _fake_price("price_starter_valid", currency="eur"),
        "price_growth_valid": _fake_price("price_growth_valid"),
    }
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=_retrieve_side_effect(mapping),
    ):
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is False
        assert status.error is not None
        assert "price_starter_valid" in status.error
        assert "USD" in status.error


def test_stripe_api_error_fails_closed(monkeypatch):
    reset_database()
    _set_stripe_env(monkeypatch)
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=stripe.error.APIConnectionError("connection failed"),
    ):
        status = stripe_billing.validate_stripe_config()
        assert status.enabled is False
        assert status.error is not None
        assert "could not be verified" in status.error

        with patch(
            "routers.billing.stripe_billing.create_checkout_session"
        ) as create_checkout:
            signup = client.post(
                "/v1/billing/signup",
                json={
                    "company_name": "Unreachable Co",
                    "slug": "unreachable-co",
                    "email": "a@unreachable.co",
                    "plan_code": "growth",
                },
            )
    assert signup.status_code == 503
    assert signup.json()["detail"]["error"] == "billing_not_configured"
    create_checkout.assert_not_called()


def test_create_checkout_session_fails_closed_on_invalid_config(monkeypatch):
    _set_stripe_env(monkeypatch)
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=stripe.error.InvalidRequestError(
            "No such price: 'price_starter_valid'", param="id"
        ),
    ):
        with patch("app.stripe_billing.stripe.checkout.Session.create") as create:
            with pytest.raises(Exception) as excinfo:
                stripe_billing.create_checkout_session(
                    tenant_id="tenant-1",
                    tenant_slug="tenant-1",
                    plan_code="starter",
                    stripe_price_id="price_starter_valid",
                )
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["error"] == "billing_not_configured"
    create.assert_not_called()


def test_checkout_endpoint_reports_invalid_config(monkeypatch):
    _set_stripe_env(monkeypatch)
    reset_database()  # seeds plan price IDs from the env prices
    client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    with patch(
        "app.stripe_billing.stripe.Price.retrieve",
        side_effect=stripe.error.InvalidRequestError(
            "No such price: 'price_starter_valid'", param="id"
        ),
    ):
        response = client.post(
            "/v1/billing/checkout",
            json={"plan_code": "starter", "customer_email": "buyer@example.com"},
            headers=SERVICE_HEADERS,
        )
    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["error"] == "billing_not_configured"
    assert "price_starter_valid" in detail["message"]


def test_unconfigured_stripe_still_reports_card_payments_not_configured(monkeypatch):
    """No keys at all keeps the historic error (not billing_not_configured)."""
    reset_database()
    client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    response = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "No Stripe Co",
            "slug": "no-stripe-co",
            "email": "a@nostripe.co",
            "plan_code": "starter",
        },
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "card_payments_not_configured"
