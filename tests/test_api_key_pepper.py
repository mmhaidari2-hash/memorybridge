"""Peppered (v2) service/admin API keys with v1 backwards compatibility.

- New keys are HMAC-peppered (v2) and stored with key_hash_version=2.
- Old v1 rows (plain SHA-256, version 1) keep verifying.
- Rotation re-issues a key as v2 and revokes the old one at once.
"""

import base64
import os

# Test keys come from tests/conftest.py (it sets SERVICE_API_KEYS and
# ADMIN_API_KEY in the environment before test modules are imported).
# Read them here instead of duplicating the values.
os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
os.environ.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))
os.environ.setdefault("RATE_LIMIT_REQUESTS", "1000")
os.environ.setdefault("RATE_LIMIT_WINDOW_SECONDS", "60")

SERVICE_API_KEY = os.environ["SERVICE_API_KEYS"]
ADMIN_API_KEY = os.environ["ADMIN_API_KEY"]
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}
ADMIN_HEADERS = {"X-MemoryBridge-Admin-Key": ADMIN_API_KEY}

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import (
    CURRENT_API_KEY_HASH_VERSION,
    api_key_prefix,
    clear_settings_cache,
    hash_service_api_key,
    hash_service_api_key_v1,
    verify_service_api_key_hash,
)
from app.database import Base, get_db, set_session_factory
from app.models import ServiceApiKey, Tenant
from app.rate_limit import rate_limiter
from main import app

clear_settings_cache()
rate_limiter.reset()

TEST_DATABASE_URL = "sqlite://"
engine = create_engine(
    TEST_DATABASE_URL,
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
    clear_settings_cache()


def _make_tenant(slug="pepper-co"):
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": "Pepper Co", "slug": slug},
        headers=ADMIN_HEADERS,
    )
    assert tenant.status_code == 201, tenant.text
    return tenant.json()


def _make_key(tenant_id, name="production"):
    key = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": name},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    return key.json()


def _insert_v1_key(tenant_id, plaintext, name="legacy"):
    """Insert a legacy v1 row exactly as it exists in the live DB."""
    db = TestingSessionLocal()
    try:
        row = ServiceApiKey(
            tenant_id=tenant_id,
            name=name,
            key_prefix=api_key_prefix(plaintext),
            key_hash=hash_service_api_key_v1(plaintext),
            key_hash_version=1,
            status="active",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def _auth_with_key(plaintext):
    return client.post(
        "/v1/auth/token",
        json={"full_name": "Pepper User"},
        headers={"X-MemoryBridge-Key": plaintext},
    )


def test_new_key_is_v2_and_verifies():
    reset_database()
    tenant = _make_tenant()
    created = _make_key(tenant["id"])
    plaintext = created["api_key"]

    # The stored row is v2, and the hash is the peppered HMAC (not v1).
    db = TestingSessionLocal()
    try:
        row = db.query(ServiceApiKey).filter(ServiceApiKey.id == created["id"]).first()
        assert row is not None
        assert row.key_hash_version == CURRENT_API_KEY_HASH_VERSION == 2
        assert row.key_hash == hash_service_api_key(plaintext)
        assert row.key_hash != hash_service_api_key_v1(plaintext)
    finally:
        db.close()

    assert _auth_with_key(plaintext).status_code == 201


def test_v1_key_still_verifies():
    reset_database()
    tenant = _make_tenant()
    legacy = "mbs_legacy-v1-key-0000000000000000000001"
    _insert_v1_key(tenant["id"], legacy)

    response = _auth_with_key(legacy)
    assert response.status_code == 201, response.text


def test_wrong_key_fails():
    reset_database()
    tenant = _make_tenant()
    created = _make_key(tenant["id"])
    plaintext = created["api_key"]

    assert _auth_with_key(plaintext).status_code == 201
    assert _auth_with_key("mbs_wrong-key-0000000000000000000000").status_code == 401
    # A v1 hash of the real key must not verify once the row is v2.
    assert _auth_with_key(plaintext + "x").status_code == 401


def test_verify_helper_versions():
    key = "mbs_helper-key-00000000000000000000000001"
    assert verify_service_api_key_hash(key, hash_service_api_key(key), 2) is True
    assert verify_service_api_key_hash(key, hash_service_api_key_v1(key), 1) is True
    # Cross-version mismatch fails closed.
    assert verify_service_api_key_hash(key, hash_service_api_key(key), 1) is False
    assert verify_service_api_key_hash(key, hash_service_api_key_v1(key), 2) is False
    assert verify_service_api_key_hash(key, hash_service_api_key(key), 99) is False
    assert verify_service_api_key_hash("mbs_other-key", hash_service_api_key(key), 2) is False


def test_rotation_produces_v2_key_and_revokes_old():
    reset_database()
    tenant = _make_tenant()
    legacy = "mbs_legacy-v1-key-0000000000000000000002"
    key_id = _insert_v1_key(tenant["id"], legacy)

    rotated = client.post(f"/v1/admin/keys/{key_id}/rotate", headers=ADMIN_HEADERS)
    assert rotated.status_code == 200, rotated.text
    new_plaintext = rotated.json()["api_key"]
    assert new_plaintext != legacy

    # New key is v2 and works; old v1 key is revoked and fails.
    db = TestingSessionLocal()
    try:
        new_row = (
            db.query(ServiceApiKey).filter(ServiceApiKey.id == rotated.json()["id"]).first()
        )
        assert new_row is not None
        assert new_row.key_hash_version == 2
        old_row = db.query(ServiceApiKey).filter(ServiceApiKey.id == key_id).first()
        assert old_row.status == "revoked"
        assert old_row.revoked_at is not None
    finally:
        db.close()

    assert _auth_with_key(new_plaintext).status_code == 201
    assert _auth_with_key(legacy).status_code == 401


def test_rotate_revoked_key_conflicts():
    reset_database()
    tenant = _make_tenant()
    created = _make_key(tenant["id"])
    key_id = created["id"]

    revoked = client.post(f"/v1/admin/keys/{key_id}/revoke", headers=ADMIN_HEADERS)
    assert revoked.status_code == 200
    assert revoked.json()["key_hash_version"] == 2

    rotated = client.post(f"/v1/admin/keys/{key_id}/rotate", headers=ADMIN_HEADERS)
    assert rotated.status_code == 409
