"""Internal (founder) tenants: quota bypass, one-time key claim, seed.

Internal tenants are seeded by migration 0015 only — the public API
can never set the flag. They bypass plan quota/billing enforcement
(memory cap, ops cap, subscription-inactive, checkout, Stripe
snapshot suspension) while encryption, receipts, audit and tenant
isolation behave exactly as for customer tenants. The API key is
delivered once through a short-lived single-use claim; only the
claim token's hash is stored.
"""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text

from alembic import command
from alembic.config import Config
from app.billing import current_period_key
from app.config import clear_settings_cache
from app.models import (
    AuditEvent,
    FounderKeyClaim,
    ServiceApiKey,
    Tenant,
    TenantSubscription,
    UsageCounter,
    utc_now,
)
from app.stripe_billing import apply_subscription_snapshot
from tests.conftest import (
    ADMIN_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# --- helpers ----------------------------------------------------------------


def _make_tenant(slug):
    resp = client.post(
        "/v1/admin/tenants",
        json={"name": slug, "slug": slug},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _make_internal_tenant(slug):
    tenant_id = _make_tenant(slug)
    db = TestingSessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).one()
        tenant.is_internal = True
        db.commit()
    finally:
        db.close()
    return tenant_id


def _mint_claim(tenant_id):
    resp = client.post(
        f"/v1/admin/tenants/{tenant_id}/founder-claim", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["claim_path"].startswith("/founder-claim#")
    return body["claim_path"].split("#", 1)[1]


def _claim(token):
    return client.post("/v1/founder/claim", json={"token": token})


def _founder_headers(tenant_id):
    token = _mint_claim(tenant_id)
    resp = _claim(token)
    assert resp.status_code == 200, resp.text
    return {"X-MemoryBridge-Key": resp.json()["api_key"]}, resp.json()


def _new_user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(headers, user_token, summary):
    return client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=headers,
    )


# --- quota bypass ------------------------------------------------------------


def test_internal_tenant_stores_beyond_free_cap(api_client):
    tenant_id = _make_internal_tenant("founder-cap")
    headers, _ = _founder_headers(tenant_id)
    user_token = _new_user_token(headers)

    session_tokens = []
    for i in range(105):
        resp = _store(headers, user_token, f"founder memory {i}")
        assert resp.status_code == 201, resp.text
        session_tokens.append(resp.json()["session_token"])

    recall = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_tokens[-1]},
        headers=headers,
    )
    assert recall.status_code == 200, recall.text
    assert recall.json()["summary"] == "founder memory 104"

    verify = client.post(
        "/v1/memory/verify",
        json={"user_token": user_token, "session_token": session_tokens[-1]},
        headers=headers,
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["status"] == "valid"

    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["internal"] is True
    assert body["memories_used"] == 105
    assert body["memories_limit"] is None
    assert body["ops_limit"] is None
    assert body["upgrade_required"] is False


def test_normal_tenant_still_capped(api_client):
    tenant_id = _make_tenant("normal-cap")
    key = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": "production"},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    headers = {"X-MemoryBridge-Key": key.json()["api_key"]}
    user_token = _new_user_token(headers)

    first_session = None
    for i in range(100):
        resp = _store(headers, user_token, f"normal memory {i}")
        assert resp.status_code == 201, resp.text
        first_session = first_session or resp.json()["session_token"]

    over = _store(headers, user_token, "one too many")
    assert over.status_code == 402, over.text
    assert over.json()["detail"]["error"] == "memory_quota_exceeded"

    recall = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": first_session},
        headers=headers,
    )
    assert recall.status_code == 200, recall.text


def test_internal_tenant_bypasses_ops_quota_and_inactive_subscription(api_client):
    tenant_id = _make_internal_tenant("founder-ops")
    headers, _ = _founder_headers(tenant_id)
    user_token = _new_user_token(headers)

    db = TestingSessionLocal()
    try:
        sub = (
            db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .one()
        )
        sub.status = "past_due"
        usage = (
            db.query(UsageCounter)
            .filter(
                UsageCounter.tenant_id == tenant_id,
                UsageCounter.period_key == current_period_key(),
            )
            .first()
        )
        if usage is None:
            usage = UsageCounter(
                tenant_id=tenant_id,
                period_key=current_period_key(),
                ops_count=0,
            )
            db.add(usage)
        usage.ops_count = 10**9
        db.commit()
    finally:
        db.close()

    resp = _store(headers, user_token, "ops bypass probe")
    assert resp.status_code == 201, resp.text


# --- flag is seed-only --------------------------------------------------------


def test_public_api_cannot_set_internal(api_client):
    signup = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Sneaky Co",
            "slug": "sneaky-co",
            "email": "sneaky@example.com",
            "plan_code": "free",
            "is_internal": True,
            "internal": True,
        },
    )
    assert signup.status_code == 201, signup.text
    db = TestingSessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == "sneaky-co").one()
        assert tenant.is_internal is False
    finally:
        db.close()

    admin = client.post(
        "/v1/admin/tenants",
        json={"name": "Sneaky Admin", "slug": "sneaky-admin", "is_internal": True},
        headers=ADMIN_HEADERS,
    )
    assert admin.status_code == 201, admin.text
    db = TestingSessionLocal()
    try:
        tenant = db.query(Tenant).filter(Tenant.slug == "sneaky-admin").one()
        assert tenant.is_internal is False
    finally:
        db.close()


def test_internal_tenant_checkout_refused(api_client):
    tenant_id = _make_internal_tenant("founder-checkout")
    headers, _ = _founder_headers(tenant_id)
    resp = client.post(
        "/v1/billing/checkout", json={"plan_code": "starter"}, headers=headers
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["error"] == "internal_tenant"


def test_snapshot_cannot_suspend_internal_tenant(api_client):
    tenant_id = _make_internal_tenant("founder-snapshot")
    headers, _ = _founder_headers(tenant_id)
    user_token = _new_user_token(headers)

    db = TestingSessionLocal()
    try:
        applied = apply_subscription_snapshot(
            db,
            tenant_id=tenant_id,
            stripe_customer_id="cus_fake",
            stripe_subscription_id="sub_fake",
            plan_code="free",
            status="canceled",
        )
        db.commit()
        assert applied is None
        sub = (
            db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .one()
        )
        assert sub.status == "active"
        assert sub.stripe_subscription_id is None
    finally:
        db.close()

    resp = _store(headers, user_token, "still active after snapshot")
    assert resp.status_code == 201, resp.text


# --- claim flow ---------------------------------------------------------------


def test_founder_claim_flow(api_client):
    tenant_id = _make_internal_tenant("founder-claim")
    token = _mint_claim(tenant_id)

    wrong = _claim("x" * 43)
    assert wrong.status_code == 404, wrong.text

    claimed = _claim(token)
    assert claimed.status_code == 200, claimed.text
    body = claimed.json()
    assert body["api_key"].startswith("mbs_")
    assert body["slug"] == "founder-claim"
    assert len(body["recovery_codes"]) == 8

    headers = {"X-MemoryBridge-Key": body["api_key"]}
    user_token = _new_user_token(headers)
    stored = _store(headers, user_token, "claimed key works")
    assert stored.status_code == 201, stored.text
    assert stored.json()["receipt_status"] == "present"

    again = _claim(token)
    assert again.status_code == 404, again.text
    assert again.json() == wrong.json()  # identical shape: no oracle

    db = TestingSessionLocal()
    try:
        actions = [
            row.action
            for row in db.query(AuditEvent)
            .filter(AuditEvent.tenant_id == tenant_id)
            .all()
        ]
        assert "founder.claim_minted" in actions
        assert "founder.key_claimed" in actions
        for row in db.query(AuditEvent).filter(
            AuditEvent.tenant_id == tenant_id
        ).all():
            for value in (row.action, row.actor_id, row.resource_id, row.outcome):
                assert body["api_key"] not in (value or "")
    finally:
        db.close()


def test_founder_claim_remint_invalidates_prior_and_expiry_refused(api_client):
    tenant_id = _make_internal_tenant("founder-remint")
    first_token = _mint_claim(tenant_id)
    second_token = _mint_claim(tenant_id)
    assert first_token != second_token
    assert _claim(first_token).status_code == 404

    db = TestingSessionLocal()
    try:
        claim = (
            db.query(FounderKeyClaim)
            .filter(FounderKeyClaim.tenant_id == tenant_id)
            .one()
        )
        claim.expires_at = utc_now() - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert _claim(second_token).status_code == 404


def test_founder_claim_mint_refused_for_normal_tenant(api_client):
    tenant_id = _make_tenant("normal-claim")
    resp = client.post(
        f"/v1/admin/tenants/{tenant_id}/founder-claim", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 404, resp.text


def test_founder_claim_page_served(api_client):
    page = client.get("/founder-claim")
    assert page.status_code == 200, page.text
    assert "noindex" in page.text
    assert "/founder-claim.js" in page.text
    script = client.get("/founder-claim.js")
    assert script.status_code == 200, script.text
    assert "/v1/founder/claim" in script.text


# --- isolation ------------------------------------------------------------------


def test_internal_tenant_isolation(api_client):
    internal_id = _make_internal_tenant("founder-isolation")
    internal_headers, _ = _founder_headers(internal_id)
    internal_user = _new_user_token(internal_headers)
    stored = _store(internal_headers, internal_user, "internal secret")
    assert stored.status_code == 201, stored.text
    internal_session = stored.json()["session_token"]

    normal_id = _make_tenant("normal-isolation")
    key = client.post(
        f"/v1/admin/tenants/{normal_id}/keys",
        json={"name": "production"},
        headers=ADMIN_HEADERS,
    )
    normal_headers = {"X-MemoryBridge-Key": key.json()["api_key"]}
    normal_user = _new_user_token(normal_headers)

    cross = client.post(
        "/v1/memory/recall",
        json={"user_token": internal_user, "session_token": internal_session},
        headers=normal_headers,
    )
    assert cross.status_code == 404, cross.text

    cross_back = client.post(
        "/v1/memory/recall",
        json={"user_token": normal_user, "session_token": internal_session},
        headers=internal_headers,
    )
    assert cross_back.status_code == 404, cross_back.text

    wrong_key = client.post(
        "/v1/memory/recall",
        json={"user_token": internal_user, "session_token": internal_session},
        headers={"X-MemoryBridge-Key": "mbs_" + "z" * 43},
    )
    assert wrong_key.status_code == 401, wrong_key.text


# --- migration 0015 -------------------------------------------------------------


def _alembic_cfg(db_url):
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def test_migration_0015_seeds_founder_tenant(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path}/mig0015.db"
    monkeypatch.setenv("DATABASE_URL", db_url)
    clear_settings_cache()
    cfg = _alembic_cfg(db_url)
    try:
        command.upgrade(cfg, "head")
        engine = create_engine(db_url)
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT id, is_internal, status FROM tenants "
                    "WHERE slug = 'mahdi-doodombeh-dogfood'"
                )
            ).first()
            assert row is not None
            tenant_id, is_internal, status = row
            assert bool(is_internal) is True
            assert status == "active"
            sub = conn.execute(
                text(
                    "SELECT status FROM tenant_subscriptions "
                    "WHERE tenant_id = :tid"
                ),
                {"tid": tenant_id},
            ).first()
            assert sub is not None and sub[0] == "active"
            keys = conn.execute(
                text("SELECT COUNT(*) FROM service_api_keys WHERE tenant_id = :tid"),
                {"tid": tenant_id},
            ).scalar()
            assert keys == 0
            assert "founder_key_claims" in inspect(engine).get_table_names()

        # Re-running upgrade is a no-op for the seed (no duplicate).
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            count = conn.execute(
                text(
                    "SELECT COUNT(*) FROM tenants "
                    "WHERE slug = 'mahdi-doodombeh-dogfood'"
                )
            ).scalar()
            assert count == 1

        command.downgrade(cfg, "0014_subscription_memory_counter")
        with engine.connect() as conn:
            assert (
                conn.execute(
                    text(
                        "SELECT COUNT(*) FROM tenants "
                        "WHERE slug = 'mahdi-doodombeh-dogfood'"
                    )
                ).scalar()
                == 0
            )
            cols = {c["name"] for c in inspect(engine).get_columns("tenants")}
            assert "is_internal" not in cols
            assert "founder_key_claims" not in inspect(engine).get_table_names()
    finally:
        clear_settings_cache()


def test_migration_0015_tolerates_repair_healed_schema(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path}/mig0015healed.db"
    monkeypatch.setenv("DATABASE_URL", db_url)
    clear_settings_cache()
    cfg = _alembic_cfg(db_url)
    try:
        command.upgrade(cfg, "0014_subscription_memory_counter")
        engine = create_engine(db_url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "ALTER TABLE tenants ADD COLUMN is_internal "
                    "BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE founder_key_claims ("
                    "id VARCHAR PRIMARY KEY, tenant_id VARCHAR NOT NULL, "
                    "claim_token_hash VARCHAR(64) NOT NULL, "
                    "expires_at DATETIME NOT NULL, claimed_at DATETIME, "
                    "created_at DATETIME NOT NULL)"
                )
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT is_internal FROM tenants "
                    "WHERE slug = 'mahdi-doodombeh-dogfood'"
                )
            ).first()
            assert row is not None and bool(row[0]) is True
    finally:
        clear_settings_cache()
