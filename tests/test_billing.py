import os
from unittest.mock import patch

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
from app.models import Plan
from app.rate_limit import rate_limiter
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


def test_public_plans_and_billing_status():
    reset_database()
    plans = client.get("/v1/billing/plans")
    assert plans.status_code == 200
    codes = {p["code"] for p in plans.json()}
    assert codes == {"free", "starter", "growth"}

    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201

    status = client.get("/v1/billing/status", headers=SERVICE_HEADERS)
    assert status.status_code == 200
    body = status.json()
    assert body["plan_code"] == "free"
    assert body["ops_used"] >= 1
    assert body["ops_remaining"] < body["ops_limit"]


def test_ops_quota_returns_402_and_blocks_api():
    reset_database()
    with TestingSessionLocal() as db:
        ensure_plans(db)
        free = db.query(Plan).filter(Plan.code == "free").one()
        free.monthly_ops_limit = 2
        free.max_memories = 100
        db.add(free)
        db.commit()

    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201
    assert client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).status_code == 201

    blocked = client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    assert blocked.status_code == 402
    detail = blocked.json()["detail"]
    assert detail["error"] == "ops_quota_exceeded"
    assert detail["upgrade"] == "/v1/billing/checkout"


def test_memory_quota_returns_402():
    reset_database()
    with TestingSessionLocal() as db:
        ensure_plans(db)
        free = db.query(Plan).filter(Plan.code == "free").one()
        free.monthly_ops_limit = 1000
        free.max_memories = 1
        db.add(free)
        db.commit()

    user = client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS).json()["user_token"]
    first = client.post(
        "/v1/memory/store",
        json={"user_token": user, "summary": "one"},
        headers=SERVICE_HEADERS,
    )
    assert first.status_code == 201

    second = client.post(
        "/v1/memory/store",
        json={"user_token": user, "summary": "two"},
        headers=SERVICE_HEADERS,
    )
    assert second.status_code == 402
    detail = second.json()["detail"]
    assert detail["error"] == "memory_quota_exceeded"
    # The message must say reads still work, and keep limit/usage/upgrade.
    assert "still works" in detail["message"]
    assert detail["memories_limit"] == 1
    assert detail["memories_used"] == 1
    assert detail["upgrade"] == "/v1/billing/checkout"
    # And reads really do still work at the cap.
    recall = client.post(
        "/v1/memory/recall",
        json={
            "user_token": user,
            "session_token": first.json()["session_token"],
        },
        headers=SERVICE_HEADERS,
    )
    assert recall.status_code == 200
    assert recall.json()["summary"] == "one"


def test_admin_can_upgrade_plan_offline():
    reset_database()
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": "Paid Co", "slug": "paid-co"},
        headers=ADMIN_HEADERS,
    ).json()

    upgraded = client.post(
        f"/v1/admin/tenants/{tenant['id']}/plan",
        json={"plan_code": "starter"},
        headers=ADMIN_HEADERS,
    )
    assert upgraded.status_code == 200
    assert upgraded.json()["plan_code"] == "starter"
    assert upgraded.json()["ops_limit"] == 50_000


def test_checkout_requires_stripe_configuration():
    reset_database()
    client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    response = client.post(
        "/v1/billing/checkout",
        json={"plan_code": "starter", "customer_email": "buyer@example.com"},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 503


def test_public_signup_creates_tenant_and_api_key():
    reset_database()
    response = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Nova AI",
            "slug": "nova-ai",
            "email": "founder@nova.ai",
            "plan_code": "free",
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["api_key"].startswith("mbs_")
    assert body["checkout_url"] is None

    # Key works immediately
    headers = {"X-MemoryBridge-Key": body["api_key"]}
    token = client.post("/v1/auth/token", json={}, headers=headers)
    assert token.status_code == 201


def test_paid_signup_without_stripe_is_rejected_clearly():
    reset_database()
    response = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Pay Co",
            "slug": "pay-co",
            "email": "a@pay.co",
            "plan_code": "starter",
        },
    )
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "card_payments_not_configured"


def test_signup_rejects_duplicate_slug_before_stripe():
    reset_database()
    first = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Taken Co",
            "slug": "taken-co",
            "email": "a@taken.co",
            "plan_code": "free",
        },
    )
    assert first.status_code == 201

    with patch("routers.billing.stripe_billing.create_checkout_session") as create_checkout:
        create_checkout.side_effect = AssertionError("Stripe must not be called for duplicate slug")
        with patch("routers.billing.stripe_billing.stripe_enabled", return_value=True):
            with patch("routers.billing.get_settings") as settings_mock:
                settings_mock.return_value.stripe_price_starter = "price_test"
                settings_mock.return_value.stripe_price_growth = "price_test"
                second = client.post(
                    "/v1/billing/signup",
                    json={
                        "company_name": "Taken Co 2",
                        "slug": "taken-co",
                        "email": "b@taken.co",
                        "plan_code": "starter",
                    },
                )

    assert second.status_code == 409
    assert second.json()["detail"] == "Company slug already exists"
    create_checkout.assert_not_called()


def test_paid_signup_passes_slug_idempotency_key():
    reset_database()
    fake = {"checkout_url": "https://checkout.stripe.test/cs_x", "session_id": "cs_x"}
    with patch("routers.billing.stripe_billing.create_checkout_session", return_value=fake) as create_checkout:
        with patch("routers.billing.stripe_billing.stripe_enabled", return_value=True):
            with patch("routers.billing.get_settings") as settings_mock:
                settings_mock.return_value.stripe_price_starter = "price_test"
                settings_mock.return_value.stripe_price_growth = "price_test"
                response = client.post(
                    "/v1/billing/signup",
                    json={
                        "company_name": "Idem Co",
                        "slug": "idem-co",
                        "email": "a@idem.co",
                        "plan_code": "starter",
                    },
                )
    assert response.status_code == 201
    assert create_checkout.call_args.kwargs["idempotency_key"] == "signup_slug_idem-co"


def test_billing_config_endpoint():
    reset_database()
    response = client.get("/v1/billing/config")
    assert response.status_code == 200
    assert response.json()["signup_enabled"] is True
    assert response.json()["stripe_enabled"] is False
