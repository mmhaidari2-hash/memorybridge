"""B9-ADMIN (Phase B Wave 1, G6): admin error branches + suspended-tenant
authentication + the auth-failure audit-or-log handler.

Every 404/403/409 branch in routers/admin.py that the Phase A audit
(REPORT.md §3 G6) found uncovered is pinned here at the route level,
using the existing api_client fixture + admin headers:

- create tenant: slug conflict -> 409 (routers/admin.py:36-38)
- create key: unknown tenant -> 404; suspended tenant -> 403;
  deleted tenant -> 403
- revoke: unknown key -> 404; double revoke -> 200 (idempotent)
- rotate: unknown key -> 404; revoked key -> 409; suspended tenant's
  key -> 403; key whose tenant row is gone -> 404
- suspend: unknown tenant -> 404; deleted tenant -> 409
- delete: unknown tenant -> 404; double delete -> 200 (idempotent)
- assign plan: unknown tenant -> 404; deleted tenant -> 403

Suspended-tenant authentication (app/service_auth.py:176-185,
229-237):

- A suspended tenant's DB key is 401, NOT 403: suspend() sets the
  key's own status to "suspended", so verify_service_api_key rejects
  it as a non-active key before it ever looks at the tenant row. The
  brief's "suspend then call with its key -> 403 (DB key AND env
  key)" is wrong for the DB key — the 401 is already pinned by
  test_api.py::test_suspended_tenant_cannot_authenticate and by
  test_audit_shutdown_batch.py::test_suspended_tenant_key_failure_is_audited.
  This file pins the DB-key 401 again with its audit row, and pins
  the env-key 403 (default tenant suspended -> service_auth.py
  229-237), and records the discrepancy in b9-admin/REPORT.md
  rather than changing product behaviour.
- The audit-or-log handler (service_auth.py:87-88): when the audit
  write itself raises, the failure is security-logged and the
  original 401 still stands — never a 500.
"""

import logging
import uuid

import pytest

from app import audit as audit_module
from app import service_auth as service_auth_module
from app.config import api_key_prefix, hash_service_api_key, hash_service_api_key_v1
from app.database import get_db, set_session_factory
from app.models import AuditEvent, ServiceApiKey, Tenant
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    USE_POSTGRES,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

UNKNOWN_ID = "00000000-0000-4000-8000-000000000000"


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_402_audit._bind_conftest_db: other test
    modules rebind the shared session factory to their own engines at
    import/reset time, and conftest's ``api_client`` fixture does not
    rebind it — so without this, the background audit worker would
    write into whichever module's database was bound last.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _make_tenant(slug):
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": slug, "slug": slug},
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


def _suspend_tenant(tenant_id):
    resp = client.post(
        f"/v1/admin/tenants/{tenant_id}/suspend", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "suspended"
    return resp.json()


def _delete_tenant(tenant_id):
    resp = client.post(
        f"/v1/admin/tenants/{tenant_id}/delete", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "deleted"
    return resp.json()


def _auth_verify_failed_rows(tenant_id, outcome=None):
    # Assembly note (B9): since the B9-AUDIT R3-I3 change the audit row's
    # outcome is the failure reason (key_not_active / tenant_not_active /
    # hash_mismatch), not the generic "failed" — callers pin the exact
    # reason they expect; outcome=None means "no rows at all".
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        query = db.query(AuditEvent).filter(
            AuditEvent.action == "auth.verify_failed",
            AuditEvent.tenant_id == tenant_id,
        )
        if outcome is not None:
            query = query.filter(AuditEvent.outcome == outcome)
        return query.all()


# --- unknown id -> 404, one parametrized test per admin route --------------


@pytest.mark.parametrize(
    "url,json_body",
    [
        (f"/v1/admin/tenants/{UNKNOWN_ID}/keys", {"name": "x"}),
        (f"/v1/admin/keys/{UNKNOWN_ID}/revoke", None),
        (f"/v1/admin/keys/{UNKNOWN_ID}/rotate", None),
        (f"/v1/admin/tenants/{UNKNOWN_ID}/suspend", None),
        (f"/v1/admin/tenants/{UNKNOWN_ID}/delete", None),
        (f"/v1/admin/tenants/{UNKNOWN_ID}/plan", {"plan_code": "starter"}),
    ],
)
def test_admin_route_unknown_id_returns_404(api_client, url, json_body):
    _bind_conftest_db()
    resp = client.post(url, json=json_body, headers=ADMIN_HEADERS)
    assert resp.status_code == 404, resp.text
    assert "not found" in resp.json()["detail"].lower()


# --- create tenant: slug conflict -> 409 ------------------------------------


def test_create_tenant_slug_conflict_returns_409(api_client):
    _bind_conftest_db()
    _make_tenant("g6-dup-co")
    resp = client.post(
        "/v1/admin/tenants",
        json={"name": "Copy Co", "slug": "g6-dup-co"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Tenant slug already exists"


# --- create key: wrong-state tenant -> 403 ----------------------------------


def test_create_key_for_suspended_tenant_returns_403(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-key-susp")
    _suspend_tenant(tenant["id"])
    resp = client.post(
        f"/v1/admin/tenants/{tenant['id']}/keys",
        json={"name": "late-key"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"


def test_create_key_for_deleted_tenant_returns_403(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-key-del")
    _delete_tenant(tenant["id"])
    resp = client.post(
        f"/v1/admin/tenants/{tenant['id']}/keys",
        json={"name": "late-key"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"


# --- revoke: double revoke is idempotent 200 --------------------------------


def test_revoke_twice_is_idempotent_200(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-revoke-twice")
    key = _make_key(tenant["id"])
    first = client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=ADMIN_HEADERS)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "revoked"
    second = client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=ADMIN_HEADERS)
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "revoked"
    assert second.json()["revoked_at"] == first.json()["revoked_at"]


# --- rotate: wrong-state -> 409 / 403 / 404 ----------------------------------


def test_rotate_revoked_key_returns_409(api_client):
    """Route-level pin of routers/admin.py rotate 409.

    Duplicates the pin in test_api_key_pepper.py::
    test_rotate_revoked_key_conflicts (which owns the pepper
    behaviour); this file owns the admin error-branch matrix, so the
    409 lives here too.
    """
    _bind_conftest_db()
    tenant = _make_tenant("g6-rotate-revoked")
    key = _make_key(tenant["id"])
    revoked = client.post(f"/v1/admin/keys/{key['id']}/revoke", headers=ADMIN_HEADERS)
    assert revoked.status_code == 200, revoked.text
    resp = client.post(f"/v1/admin/keys/{key['id']}/rotate", headers=ADMIN_HEADERS)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "API key is already revoked"


def test_rotate_key_of_suspended_tenant_returns_403(api_client):
    """Suspend invalidates the key (status "suspended", not "revoked"),
    so rotate passes the revoked check and fails on the tenant."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-rotate-susp")
    key = _make_key(tenant["id"])
    _suspend_tenant(tenant["id"])
    resp = client.post(f"/v1/admin/keys/{key['id']}/rotate", headers=ADMIN_HEADERS)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"


def test_rotate_key_with_missing_tenant_returns_404(api_client):
    """A key row whose tenant row is gone (direct DB insert with a
    fabricated tenant_id — no API path creates one, since tenant
    delete is a soft delete).

    SQLite-only: Postgres enforces the service_api_keys -> tenants
    FK, so the orphan-key state cannot be constructed there at all —
    the branch is pinned by this test on SQLite and is defensive-only
    on Postgres."""
    if USE_POSTGRES:
        pytest.skip("Postgres FK forbids an orphan key row")
    _bind_conftest_db()
    plaintext = f"mbs_g6-orphan-{uuid.uuid4().hex[:16]}"
    with TestingSessionLocal() as db:
        row = ServiceApiKey(
            tenant_id="00000000-0000-4000-8000-000000000099",
            name="orphan",
            key_prefix=api_key_prefix(plaintext),
            key_hash=hash_service_api_key(plaintext),
            key_hash_version=2,
            status="active",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        key_id = row.id
    resp = client.post(f"/v1/admin/keys/{key_id}/rotate", headers=ADMIN_HEADERS)
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Tenant not found"


# --- suspend / delete: wrong-state ------------------------------------------


def test_suspend_deleted_tenant_returns_409(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-susp-del")
    _delete_tenant(tenant["id"])
    resp = client.post(
        f"/v1/admin/tenants/{tenant['id']}/suspend", headers=ADMIN_HEADERS
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Tenant is already deleted"


def test_delete_twice_is_idempotent_200(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-del-twice")
    first = _delete_tenant(tenant["id"])
    second = client.post(
        f"/v1/admin/tenants/{tenant['id']}/delete", headers=ADMIN_HEADERS
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "deleted"
    assert second.json()["slug"] == first["slug"]
    assert second.json()["deleted_at"] == first["deleted_at"]


def test_delete_tenant_with_long_slug_truncates(api_client):
    """routers/admin.py:284: the -deleted- suffix is 28 chars, so a
    100-char slug is cut to 72 before the suffix is appended — the
    rewritten slug stays within the 100-char column."""
    _bind_conftest_db()
    long_slug = "g6-" + "x" * 97  # 100 chars, matches the slug pattern
    tenant = _make_tenant(long_slug)
    deleted = _delete_tenant(tenant["id"])
    assert len(deleted["slug"]) == 100
    assert deleted["slug"].startswith("g6-" + "x" * 69)
    assert "-deleted-" in deleted["slug"]


def test_delete_tenant_revokes_its_keys(api_client):
    """routers/admin.py:290-292: soft delete revokes every
    active/suspended key, so the keys stop authenticating at once."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-del-keys")
    key_a = _make_key(tenant["id"], name="a")
    key_b = _make_key(tenant["id"], name="b")
    _delete_tenant(tenant["id"])
    with TestingSessionLocal() as db:
        rows = (
            db.query(ServiceApiKey)
            .filter(ServiceApiKey.tenant_id == tenant["id"])
            .all()
        )
        assert len(rows) == 2
        assert all(r.status == "revoked" for r in rows)
        assert all(r.revoked_at is not None for r in rows)
    for key in (key_a, key_b):
        resp = client.post(
            "/v1/auth/token",
            json={},
            headers={"X-MemoryBridge-Key": key["api_key"]},
        )
        assert resp.status_code == 401, resp.text


# --- assign plan: wrong-state ------------------------------------------------


def test_assign_plan_to_deleted_tenant_returns_403(api_client):
    _bind_conftest_db()
    tenant = _make_tenant("g6-plan-del")
    _delete_tenant(tenant["id"])
    resp = client.post(
        f"/v1/admin/tenants/{tenant['id']}/plan",
        json={"plan_code": "starter"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is deleted"


def test_assign_plan_to_suspended_tenant_succeeds(api_client):
    """Boundary: assign-plan rejects only deleted tenants, not
    suspended ones (routers/admin.py checks status == "deleted").
    Pinning the current behaviour so a future fail-closed change
    shows up here instead of silently changing."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-plan-susp")
    _suspend_tenant(tenant["id"])
    resp = client.post(
        f"/v1/admin/tenants/{tenant['id']}/plan",
        json={"plan_code": "starter"},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["plan_code"] == "starter"


# --- suspended-tenant authentication ------------------------------------------


def test_suspended_tenant_db_key_returns_401_with_audit_row(api_client):
    """Suspend sets the key status to "suspended", so auth rejects the
    key itself (401 key_not_active) before checking the tenant.
    Already pinned by test_api.py and test_audit_shutdown_batch.py;
    this pins the audit row shape too: actor_id is the key prefix,
    never the full key."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-susp-auth-db")
    key = _make_key(tenant["id"])
    _suspend_tenant(tenant["id"])
    audit_module.flush_audit(timeout=5)

    resp = client.post(
        "/v1/memory/store",
        json={"user_token": "mb_unused", "summary": "never lands"},
        headers={"X-MemoryBridge-Key": key["api_key"]},
    )
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "Invalid service API key"

    rows = _auth_verify_failed_rows(tenant["id"], "key_not_active")
    assert len(rows) == 1
    assert rows[0].actor_type == "service_key"
    assert rows[0].actor_id == key["key_prefix"]
    assert key["api_key"] not in (rows[0].actor_id or "")


def test_suspended_default_tenant_env_key_returns_403(api_client):
    """Env keys have no DB row to suspend, so a suspended default
    tenant reaches the tenant check in service_auth.py:229-237 and
    gets 403 tenant_not_active — the only suspended-tenant path
    that returns 403."""
    _bind_conftest_db()
    # First call creates the default tenant (env-key bootstrap).
    created = client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    assert created.status_code == 201, created.text
    with TestingSessionLocal() as db:
        default = db.query(Tenant).filter(Tenant.slug == "default").one()
        default_id = default.id
    _suspend_tenant(default_id)
    audit_module.flush_audit(timeout=5)

    resp = client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"

    rows = _auth_verify_failed_rows(default_id, "tenant_not_active")
    assert len(rows) == 1
    assert rows[0].actor_type == "service_key"
    assert rows[0].resource_type == "service_api_key"


def test_db_key_with_suspended_tenant_returns_403(api_client):
    """service_auth.py:176-185, tenant_not_active half: the key row
    is still active but the tenant row is not. The API cannot build
    this state (suspend() suspends the keys too), so the tenant row
    is flipped directly in the DB — the same state a suspend racing
    an in-flight key-creation would leave. Auth rejects with 403
    (not the key's 401) and audits it, since the tenant is known."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-dbkey-susp")
    key = _make_key(tenant["id"])
    with TestingSessionLocal() as db:
        row = db.query(Tenant).filter(Tenant.id == tenant["id"]).one()
        row.status = "suspended"
        db.commit()
    audit_module.flush_audit(timeout=5)

    resp = client.post(
        "/v1/auth/token",
        json={},
        headers={"X-MemoryBridge-Key": key["api_key"]},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"

    rows = _auth_verify_failed_rows(tenant["id"], "tenant_not_active")
    assert len(rows) == 1
    assert rows[0].actor_id == key["key_prefix"]
    assert key["api_key"] not in (rows[0].actor_id or "")


def test_db_key_with_missing_tenant_returns_403_and_logs(api_client, caplog):
    """service_auth.py:176-185, tenant_missing half: the key row
    exists but its tenant row is gone. No tenant can be identified,
    so nothing is audited (the FK forbids it) — the attempt is only
    security-logged, and the answer is still 403, not 500.

    SQLite-only: Postgres enforces the service_api_keys -> tenants
    FK, so the orphan-key state cannot be constructed there at all —
    the branch is pinned by this test on SQLite and is defensive-only
    on Postgres."""
    if USE_POSTGRES:
        pytest.skip("Postgres FK forbids an orphan key row")
    _bind_conftest_db()
    plaintext = f"mbs_g6-missing-{uuid.uuid4().hex[:16]}"
    fake_tenant_id = "00000000-0000-4000-8000-000000000098"
    with TestingSessionLocal() as db:
        row = ServiceApiKey(
            tenant_id=fake_tenant_id,
            name="orphan",
            key_prefix=api_key_prefix(plaintext),
            key_hash=hash_service_api_key(plaintext),
            key_hash_version=2,
            status="active",
        )
        db.add(row)
        db.commit()

    with caplog.at_level(logging.WARNING, logger="memorybridge.security"):
        resp = client.post(
            "/v1/auth/token",
            json={},
            headers={"X-MemoryBridge-Key": plaintext},
        )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Tenant is not active"
    assert audit_module.flush_audit(timeout=5) is True
    assert _auth_verify_failed_rows(fake_tenant_id) == []
    assert "auth_verify_failed reason=tenant_missing" in caplog.text
    assert plaintext not in caplog.text


# --- audit-or-log handler: audit failure must not become a 500 ---------------


def test_auth_failure_audit_error_is_logged_not_500(api_client, monkeypatch, caplog):
    """service_auth.py:87-88: _audit_or_log_auth_failure never raises.
    Build the hash_mismatch path (a v1 hash stored with version 2:
    the row is found by the v1 lookup, then fails the v2 check), make
    record_audit raise, and assert the attempt is still a 401 with
    the failure security-logged (prefix only)."""
    _bind_conftest_db()
    tenant = _make_tenant("g6-audit-error")
    plaintext = f"mbs_g6-mismatch-{uuid.uuid4().hex[:16]}"
    with TestingSessionLocal() as db:
        row = ServiceApiKey(
            tenant_id=tenant["id"],
            name="inconsistent",
            key_prefix=api_key_prefix(plaintext),
            key_hash=hash_service_api_key_v1(plaintext),
            key_hash_version=2,  # inconsistent: v1 hash, v2 version
            status="active",
        )
        db.add(row)
        db.commit()

    def _boom(*args, **kwargs):
        raise RuntimeError("audit store is down")

    monkeypatch.setattr(service_auth_module, "record_audit", _boom)

    with caplog.at_level(logging.ERROR, logger="memorybridge.security"):
        resp = client.post(
            "/v1/auth/token",
            json={},
            headers={"X-MemoryBridge-Key": plaintext},
        )
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"] == "Invalid service API key"
    assert "auth_verify_failed_audit_error" in caplog.text
    assert "reason=hash_mismatch" in caplog.text
    assert api_key_prefix(plaintext) in caplog.text
    assert plaintext not in caplog.text
