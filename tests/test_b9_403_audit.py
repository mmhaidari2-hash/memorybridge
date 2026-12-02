"""B9-ADMIN (Phase B Wave 1, G24-audit-half): 403 tenant_not_active from
enforce_and_meter writes one audit row, same shape as the 402 rows.

The product change (routers/memory.py::_enforce_and_meter_audited and
routers/auth.py::create_token) extends the 402-AUDIT pattern: a 403
with detail.error == "tenant_not_active" is audited with outcome
"tenant_not_active", action = the route's action, actor service_key,
resource_id None (the session was not resolved before metering), and
the exception re-raised unchanged. The ``unsuspend`` endpoint half of
G24 is OUT of scope (owner decision pending) — nothing for it here.

Reachability: auth itself rejects a suspended tenant's DB key with
401 (key suspended) and an env key with 403, so the enforce_and_meter
403 is only reachable when the tenant stops being active BETWEEN
authentication and metering — an admin suspend landing mid-request.
The route tests below reproduce that window deterministically: they
monkeypatch the route module's ``enforce_and_meter`` with a wrapper
that flips the tenant to "suspended" in the request's own session
(uncommitted — rolled back when the session closes) and then calls
the real ``enforce_and_meter``. The direct helper test flips the row
in the DB and calls ``_enforce_and_meter_audited`` without HTTP.

Audit assertions use ``flush_audit`` (see test_402_audit.py): the
audit worker writes asynchronously, so rows are only asserted after
the queue has drained.
"""

import pytest
from sqlalchemy import text
from starlette.requests import Request

import routers.auth as auth_router
import routers.memory as memory_router
from app import audit as audit_module
from app.auth_context import AuthContext
from app.billing import enforce_and_meter as real_enforce_and_meter
from app.database import get_db, set_session_factory
from app.models import AuditEvent, Tenant
from fastapi import HTTPException
from main import app
from routers.memory import _enforce_and_meter_audited
from tests.conftest import (
    ADMIN_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_402_audit._bind_conftest_db.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _make_tenant_key(slug):
    """Create a tenant + service key via the admin API.

    Returns (headers, tenant_id, key_id).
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
    return {"X-MemoryBridge-Key": key.json()["api_key"]}, tenant_id, key.json()["id"]


def _new_user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store_one(headers, user_token, summary="403 probe memory"):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["session_token"]


def _audit_rows(action, outcome):
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .all()
        )


def _assert_no_secret_leak(rows, *secrets):
    for row in rows:
        blob = "|".join(
            str(v)
            for v in (
                row.tenant_id,
                row.actor_type,
                row.actor_id,
                row.action,
                row.resource_type,
                row.resource_id,
                row.outcome,
                row.request_id,
            )
            if v is not None
        )
        for secret in secrets:
            assert secret not in blob, f"secret leaked into audit row: {secret!r}"


def _suspend_mid_request_wrapper(real_fn):
    """Wrap enforce_and_meter so the tenant is suspended between auth
    and metering — the only window in which the metering 403 fires.

    The flip is an uncommitted UPDATE on the request's own session,
    expired so the real function re-reads the row, and rolled back in
    the wrapper when the real function raises — so the tenant is
    active again before the 403-audit row is even enqueued.
    """

    def _wrapper(db, tenant_id, *, creating_memory=False):
        db.execute(
            text("UPDATE tenants SET status='suspended' WHERE id=:id"),
            {"id": tenant_id},
        )
        db.expire_all()
        try:
            return real_fn(db, tenant_id, creating_memory=creating_memory)
        except HTTPException:
            # Roll the flip back before the 403-audit row is enqueued:
            # the audit worker shares this suite's single StaticPool
            # connection, so its commit would otherwise persist this
            # session's uncommitted UPDATE.
            db.rollback()
            raise

    return _wrapper


def _request():
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/memory/store",
            "headers": [],
        }
    )


# --- store / recall / update: metering 403 audited once ----------------------


def test_store_403_tenant_not_active_audits_once(api_client, monkeypatch):
    _bind_conftest_db()
    headers, tenant_id, _ = _make_tenant_key("403-store")
    user_token = _new_user_token(headers)
    monkeypatch.setattr(
        memory_router,
        "enforce_and_meter",
        _suspend_mid_request_wrapper(real_enforce_and_meter),
    )

    blocked = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": "refused mid-flight"},
        headers=headers,
    )
    assert blocked.status_code == 403, blocked.text
    detail = blocked.json()["detail"]
    assert detail["error"] == "tenant_not_active"
    assert detail["status"] == "suspended"

    rows = _audit_rows("memory.store", "tenant_not_active")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == tenant_id
    assert row.actor_type == "service_key"
    assert row.resource_type == "memory"
    assert row.resource_id is None  # session not resolved before metering
    _assert_no_secret_leak(
        rows, user_token, "refused mid-flight", headers["X-MemoryBridge-Key"]
    )


def test_recall_403_tenant_not_active_audits_once(api_client, monkeypatch):
    _bind_conftest_db()
    headers, tenant_id, _ = _make_tenant_key("403-recall")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)
    monkeypatch.setattr(
        memory_router,
        "enforce_and_meter",
        _suspend_mid_request_wrapper(real_enforce_and_meter),
    )

    blocked = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["detail"]["error"] == "tenant_not_active"

    rows = _audit_rows("memory.recall", "tenant_not_active")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, session_token)


def test_update_403_tenant_not_active_audits_once(api_client, monkeypatch):
    _bind_conftest_db()
    headers, tenant_id, _ = _make_tenant_key("403-update")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)
    monkeypatch.setattr(
        memory_router,
        "enforce_and_meter",
        _suspend_mid_request_wrapper(real_enforce_and_meter),
    )

    blocked = client.put(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": session_token,
            "summary": "never lands",
        },
        headers=headers,
    )
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["detail"]["error"] == "tenant_not_active"

    rows = _audit_rows("memory.update", "tenant_not_active")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, session_token, "never lands")


# --- token creation: metering 403 audited once -------------------------------


def test_token_creation_403_tenant_not_active_audits_once(api_client, monkeypatch):
    _bind_conftest_db()
    headers, tenant_id, _ = _make_tenant_key("403-token")
    monkeypatch.setattr(
        auth_router,
        "enforce_and_meter",
        _suspend_mid_request_wrapper(real_enforce_and_meter),
    )

    blocked = client.post("/v1/auth/token", json={}, headers=headers)
    assert blocked.status_code == 403, blocked.text
    assert blocked.json()["detail"]["error"] == "tenant_not_active"

    rows = _audit_rows("auth.token_create", "tenant_not_active")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == tenant_id
    assert row.actor_type == "service_key"
    assert row.resource_type == "user"
    assert row.resource_id is None  # no user row exists for a refused token
    _assert_no_secret_leak(rows, headers["X-MemoryBridge-Key"])


# --- direct helper test: no HTTP, no race window ----------------------------


def test_enforce_and_meter_audited_helper_403_direct(api_client):
    """Call _enforce_and_meter_audited with the tenant row already
    suspended in the DB (key left active — auth is not involved here)
    and assert the 403 + exactly one audit row."""
    _bind_conftest_db()
    headers, tenant_id, key_id = _make_tenant_key("403-helper")
    with TestingSessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.id == tenant_id).one()
        tenant.status = "suspended"
        db.commit()

    auth = AuthContext(
        tenant_id=tenant_id,
        tenant_slug="403-helper",
        key_source="db",
        key_id=key_id,
        key_hash="deadbeef",
        key_prefix="mbs_test",
    )
    with TestingSessionLocal() as db:
        with pytest.raises(HTTPException) as excinfo:
            _enforce_and_meter_audited(
                db, auth, _request(), action="memory.store", creating_memory=True
            )
    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error"] == "tenant_not_active"

    rows = _audit_rows("memory.store", "tenant_not_active")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_id is None


# --- metering semantics unchanged --------------------------------------------


def test_failed_403_does_not_burn_quota(api_client, monkeypatch):
    """Three mid-flight refusals later the counter has not moved, and
    each refusal still wrote its own audit row."""
    _bind_conftest_db()
    headers, tenant_id, _ = _make_tenant_key("403-no-burn")
    user_token = _new_user_token(headers)  # op 1
    _store_one(headers, user_token)  # op 2
    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200, status.text
    assert status.json()["ops_used"] == 2

    monkeypatch.setattr(
        memory_router,
        "enforce_and_meter",
        _suspend_mid_request_wrapper(real_enforce_and_meter),
    )
    for _ in range(3):
        assert (
            client.post(
                "/v1/memory/store",
                json={"user_token": user_token, "summary": "refused"},
                headers=headers,
            ).status_code
            == 403
        )
    # The mid-request flips were rolled back with the request session,
    # so the tenant is active again and the counter reads unchanged.
    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200, status.text
    assert status.json()["ops_used"] == 2

    rows = _audit_rows("memory.store", "tenant_not_active")
    assert len(rows) == 3  # one row per refusal, none lost, none duplicated
