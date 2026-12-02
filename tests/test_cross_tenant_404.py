"""Regression tests: another tenant's user_token must return 404, never 500.

Customer E2E (1 Dec 2026) found that recall/list with a valid service key
presenting ANOTHER tenant's user_token returned 500
``{"detail": "Internal Server Error"}`` instead of 404, reproduced 3x with
no data leaked. Root cause: ``get_user()`` upserts; on IntegrityError the
fallback ``.one()`` filters by tenant_id + hash, finds nothing, and raises
``NoResultFound`` unhandled. The bug fires on ALL FOUR memory endpoints
(recall, list, update, delete) — they all resolve the user through
``get_user()`` first — so all four are covered here.

Why each test adds a UNIQUE INDEX first: the SQLAlchemy model only
declares the composite (tenant_id, user_token_hash) unique constraint, so
a plain SQLite test database would let the cross-tenant insert succeed
and the test would pass even on the unfixed code. Production Postgres
still enforces a globally-unique index on users.user_token_hash
(migration 0001 created ``ix_users_user_token_hash`` unique, and the
live 500 proves that global uniqueness is still in effect there) — that
global uniqueness is what makes the upsert collide and the fallback
raise. The index below reproduces the production schema condition, so
these tests fail on the unfixed code (500) and pass on the fixed code
(404). The ``api_client`` fixture drops/recreates all tables per test
in SQLite mode, so the extra index never leaks into other test files;
in PG mode the reset truncates instead, so the module fixture below
drops the index when this file finishes.
"""

import pytest
from sqlalchemy import text

from app.models import User
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    engine,
)

GENERIC_NOT_FOUND = "Memory session not found"


def _apply_production_user_token_uniqueness():
    """Mirror production Postgres: user_token_hash globally unique.

    IF NOT EXISTS: in PG mode the per-test reset truncates tables but
    keeps indexes, so the second test in this file would otherwise fail
    with DuplicateTable. The index is dropped by the module fixture
    below, so it never leaks into later test files (in SQLite mode the
    per-test drop_all/create_all already removed it).
    """
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_token_hash_prod "
                "ON users (user_token_hash)"
            )
        )


@pytest.fixture(autouse=True, scope="module")
def _drop_production_user_token_uniqueness():
    """Drop the production-mirror index when this module finishes.

    PG mode only needs this: SQLite's per-test drop_all already removes
    the index, but PG's TRUNCATE reset keeps it — without this teardown
    it would leak into later files and change store behaviour there
    (a foreign user_token would collide and 404 instead of 201).
    """
    yield
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uq_users_token_hash_prod"))


def _make_tenant_with_memory(slug):
    """Create a tenant + key, a user token, and one stored memory under it.

    Returns (tenant_headers, user_token, session_token).
    """
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": slug, "slug": slug},
        headers=ADMIN_HEADERS,
    )
    assert tenant.status_code == 201, tenant.text
    tenant_id = tenant.json()["id"]

    key = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": "production"},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    headers = {"X-MemoryBridge-Key": key.json()["api_key"]}

    user_token = client.post(
        "/v1/auth/token",
        json={"full_name": "Tenant User"},
        headers=headers,
    ).json()["user_token"]

    store = client.post(
        "/v1/memory/store",
        json={
            "user_token": user_token,
            "summary": "tenant secret",
            "stage": "onboarding",
        },
        headers=headers,
    )
    assert store.status_code == 201, store.text
    return headers, user_token, store.json()["session_token"]


def test_cross_tenant_recall_returns_404_not_500(api_client):
    _apply_production_user_token_uniqueness()
    _, user_token, session_token = _make_tenant_with_memory("acme-ai")

    # Default env key presenting the OTHER tenant's user_token + session.
    response = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == GENERIC_NOT_FOUND
    assert "tenant secret" not in response.text
    # The failed cross-tenant call must not leave a shadow user behind.
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1


def test_cross_tenant_list_returns_404_not_500(api_client):
    _apply_production_user_token_uniqueness()
    _, user_token, _ = _make_tenant_with_memory("acme-ai")

    response = client.post(
        "/v1/memory/list",
        json={"user_token": user_token},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == GENERIC_NOT_FOUND
    assert "tenant secret" not in response.text
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1


def test_cross_tenant_update_returns_404_not_500(api_client):
    _apply_production_user_token_uniqueness()
    headers, user_token, session_token = _make_tenant_with_memory("acme-ai")

    response = client.put(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": session_token,
            "summary": "attacker overwrite",
            "stage": "active",
        },
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == GENERIC_NOT_FOUND
    assert "tenant secret" not in response.text
    assert "attacker overwrite" not in response.text
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1
    # The memory is untouched: the owner still reads the original summary.
    still_there = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert still_there.status_code == 200
    assert still_there.json()["summary"] == "tenant secret"


def test_cross_tenant_delete_returns_404_not_500(api_client):
    _apply_production_user_token_uniqueness()
    headers, user_token, session_token = _make_tenant_with_memory("acme-ai")

    response = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )

    assert response.status_code == 404
    assert response.json()["detail"] == GENERIC_NOT_FOUND
    assert "tenant secret" not in response.text
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1
    # The memory survives: the owner can still recall it.
    still_there = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert still_there.status_code == 200
    assert still_there.json()["summary"] == "tenant secret"


def test_same_tenant_recall_still_works(api_client):
    _apply_production_user_token_uniqueness()
    headers, user_token, session_token = _make_tenant_with_memory("acme-ai")

    response = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["summary"] == "tenant secret"
