"""RapidAPI marketplace channel (proxy-secret auth + auto-provisioning).

Rapid's runtime proxies marketplace requests with X-RapidAPI-Proxy-Secret
(the only trustworthy marketplace signal), X-RapidAPI-User, and
X-RapidAPI-Subscription. A verified subscriber is auto-provisioned a
tenant plus an internal service key that never leaves the server, and
the tenant plan follows the subscription header. The direct
x-memorybridge-key path and unauthenticated public-verify must behave
exactly as before. Follows tests/test_public_verify.py patterns.
"""

import re

import pytest

from app.config import clear_settings_cache
from app.models import Plan, ServiceApiKey, Tenant, TenantSubscription
from tests.conftest import SERVICE_HEADERS, TestingSessionLocal, api_client, client  # noqa: F401

TEST_PROXY_SECRET = "test-rapidapi-proxy-secret-0123456789"


@pytest.fixture(autouse=True)
def _rapidapi_env(monkeypatch):
    monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", TEST_PROXY_SECRET)
    clear_settings_cache()
    yield
    clear_settings_cache()


# --- helpers ---------------------------------------------------------------


def _rapid_headers(user="alice", plan="BASIC", secret=TEST_PROXY_SECRET):
    headers = {"X-RapidAPI-Proxy-Secret": secret}
    if user is not None:
        headers["X-RapidAPI-User"] = user
    if plan is not None:
        headers["X-RapidAPI-Subscription"] = plan
    return headers


def _create_token(headers):
    resp = client.post(
        "/v1/auth/token", json={"full_name": "RapidAPI User"}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(headers, user_token, summary="Ada prefers oat-milk flat whites, no sugar."):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary, "stage": "onboarding"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _recall(headers, user_token, session_token):
    return client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )


def _tenant_by_slug(slug):
    with TestingSessionLocal() as db:
        return db.query(Tenant).filter(Tenant.slug == slug).first()


def _plan_code_for_slug(slug):
    with TestingSessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.slug == slug).one()
        sub = (
            db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant.id)
            .one()
        )
        return db.query(Plan).filter(Plan.id == sub.plan_id).one().code


# --- happy path ------------------------------------------------------------


def test_rapidapi_store_recall_roundtrip_signed_receipt(api_client):
    headers = _rapid_headers()
    user_token = _create_token(headers)
    stored = _store(headers, user_token)

    receipt = stored["receipt"]
    assert re.fullmatch(r"[0-9a-f]{64}", receipt["signature"])
    assert re.fullmatch(r"[0-9a-f]{64}", receipt["content_sha256"])
    assert stored["receipt_status"] == "present"

    recalled = _recall(headers, user_token, stored["session_token"])
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "Ada prefers oat-milk flat whites, no sugar."


def test_rapidapi_provisioning_idempotent(api_client):
    headers = _rapid_headers(user="alice")
    _create_token(headers)
    _create_token(headers)

    with TestingSessionLocal() as db:
        tenants = db.query(Tenant).filter(Tenant.slug == "rapidapi-alice").all()
        assert len(tenants) == 1
        keys = (
            db.query(ServiceApiKey)
            .filter(
                ServiceApiKey.tenant_id == tenants[0].id,
                ServiceApiKey.name == "rapidapi:alice",
            )
            .all()
        )
        assert len(keys) == 1
        assert keys[0].status == "active"


def test_rapidapi_two_users_isolated(api_client):
    alice = _rapid_headers(user="alice")
    bob = _rapid_headers(user="bob")

    alice_token = _create_token(alice)
    stored = _store(alice, alice_token, summary="Alice's private fact.")

    # Bob presenting Alice's tokens gets the generic cross-tenant 404.
    foreign = _recall(bob, alice_token, stored["session_token"])
    assert foreign.status_code == 404, foreign.text

    # Bob's own flow works under his own tenant.
    bob_token = _create_token(bob)
    bob_stored = _store(bob, bob_token, summary="Bob's own fact.")
    own = _recall(bob, bob_token, bob_stored["session_token"])
    assert own.status_code == 200, own.text
    assert own.json()["summary"] == "Bob's own fact."

    assert _tenant_by_slug("rapidapi-alice").id != _tenant_by_slug("rapidapi-bob").id


def test_rapidapi_plan_upgrade_via_header(api_client):
    _create_token(_rapid_headers(user="carol", plan="BASIC"))
    assert _plan_code_for_slug("rapidapi-carol") == "free"

    _create_token(_rapid_headers(user="carol", plan="PRO"))
    assert _plan_code_for_slug("rapidapi-carol") == "starter"

    _create_token(_rapid_headers(user="carol", plan="ULTRA"))
    assert _plan_code_for_slug("rapidapi-carol") == "growth"

    _create_token(_rapid_headers(user="carol", plan="BASIC"))
    assert _plan_code_for_slug("rapidapi-carol") == "free"


def test_rapidapi_unknown_subscription_defaults_free(api_client):
    _create_token(_rapid_headers(user="dave", plan="SOMETHING-ELSE"))
    assert _plan_code_for_slug("rapidapi-dave") == "free"


def test_rapidapi_slug_collision_gets_hash_suffix(api_client):
    # A direct signup already owns the slug rapidapi-bob.
    signup = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Bob Direct Ltd",
            "slug": "rapidapi-bob",
            "email": "bob@example.com",
            "plan_code": "free",
        },
    )
    assert signup.status_code == 201, signup.text
    direct_tenant_id = signup.json()["tenant_id"]

    _create_token(_rapid_headers(user="bob"))

    with TestingSessionLocal() as db:
        rapid_tenants = (
            db.query(Tenant)
            .filter(Tenant.slug.like("rapidapi-bob%"), Tenant.id != direct_tenant_id)
            .all()
        )
        assert len(rapid_tenants) == 1
        assert re.fullmatch(r"rapidapi-bob-[0-9a-f]{8}", rapid_tenants[0].slug)


# --- rejection paths -------------------------------------------------------


def test_rapidapi_wrong_secret_403(api_client):
    resp = client.post(
        "/v1/auth/token",
        json={"full_name": "Mallory"},
        headers=_rapid_headers(secret="wrong-secret-wrong-secret"),
    )
    assert resp.status_code == 403, resp.text
    assert _tenant_by_slug("rapidapi-alice") is None


def test_rapidapi_missing_user_403(api_client):
    resp = client.post(
        "/v1/auth/token",
        json={"full_name": "No User"},
        headers=_rapid_headers(user=None),
    )
    assert resp.status_code == 403, resp.text


def test_rapidapi_channel_disabled_403(api_client, monkeypatch):
    monkeypatch.delenv("RAPIDAPI_PROXY_SECRET", raising=False)
    clear_settings_cache()
    resp = client.post(
        "/v1/auth/token",
        json={"full_name": "Alice"},
        headers=_rapid_headers(),
    )
    assert resp.status_code == 403, resp.text
    assert _tenant_by_slug("rapidapi-alice") is None


def test_rapidapi_suspended_tenant_403(api_client):
    headers = _rapid_headers(user="erin")
    _create_token(headers)

    with TestingSessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.slug == "rapidapi-erin").one()
        tenant.status = "suspended"
        db.add(tenant)
        db.commit()

    resp = client.post(
        "/v1/auth/token", json={"full_name": "Erin"}, headers=headers
    )
    assert resp.status_code == 403, resp.text


# --- unchanged neighbors ---------------------------------------------------


def test_direct_key_auth_still_works(api_client):
    user_token = _create_token(SERVICE_HEADERS)
    stored = _store(SERVICE_HEADERS, user_token, summary="Direct path fact.")
    recalled = _recall(SERVICE_HEADERS, user_token, stored["session_token"])
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "Direct path fact."


def test_public_verify_still_works_without_auth(api_client):
    headers = _rapid_headers(user="frank")
    user_token = _create_token(headers)
    stored = _store(headers, user_token, summary="Frank's verifiable fact.")

    verify = client.post(
        "/v1/memory/verify",
        json={"user_token": user_token, "session_token": stored["session_token"]},
        headers=headers,
    )
    assert verify.status_code == 200, verify.text
    assert verify.json()["status"] == "valid"

    receipt = stored["receipt"]
    body = {
        "memory_id": verify.json()["memory_id"],
        "content_sha256": receipt["content_sha256"],
        "signature": receipt["signature"],
        "key_id": receipt["key_id"],
        "issued_at": receipt["issued_at"],
        "algorithm": receipt["algorithm"],
    }
    public = client.post("/v1/memory/public-verify", json=body)  # no auth header
    assert public.status_code == 200, public.text
    assert public.json()["status"] == "valid"

    tampered = dict(body)
    tampered["signature"] = ("0" if body["signature"][0] != "0" else "1") + body[
        "signature"
    ][1:]
    caught = client.post("/v1/memory/public-verify", json=tampered)
    assert caught.status_code == 200, caught.text
    assert caught.json()["status"] == "tampered"


def test_non_ascii_proxy_secret_is_403_not_500():
    """A raw non-ASCII byte in the proxy-secret header must be a clean
    403 (counted as a failed auth attempt), never a 500: compare_digest
    raises TypeError on non-ASCII str, so the compare runs on bytes."""
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": "nonascii-user-0123456789abcde", "summary": "x"},
        headers={
            b"X-RapidAPI-Proxy-Secret": b"s\xe9cret-non-ascii-0123456789",
            b"X-RapidAPI-User": b"alice",
        },
    )
    assert resp.status_code == 403, resp.text
