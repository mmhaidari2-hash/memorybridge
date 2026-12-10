"""Regression tests: 402 quota/subscription rejections write an audit row
(402-AUDIT, polish PR piece 402).

Hard-test round 2 (fix-pr-2/REPORT.md, Q2b v1) found the gap: 98x402 ->
0 audit rows. PR #27's F1a audited failed memory outcomes (not_found /
conflict / duplicate) and failed auth, but 402s were explicitly out of
scope. This file proves every reachable 402 path writes exactly one
audit row — outcome = the 402 error code, caller tenant, no token /
summary / key material anywhere in the row — and that metering
semantics are unchanged: a refused op burns no quota, and an
idempotency replay stays quota-free even at an exhausted quota.

Audit assertions use ``flush_audit`` (see test_pool_audit_hardening):
the audit worker writes asynchronously, so rows are only asserted
after the queue has drained.
"""

from app import audit as audit_module
from app.billing import current_period_key, ensure_plans
from app.database import get_db, set_session_factory
from app.models import AuditEvent, Plan, TenantSubscription, UsageCounter
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)


# --- helpers ----------------------------------------------------------------


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_memory_fix_pr._bind_conftest_db: other test
    modules rebind the shared session factory to their own engines at
    import/reset time, and conftest's ``api_client`` fixture does not
    rebind it — so without this, the background audit worker would write
    into whichever module's database was bound last and this file's
    audit assertions (which query conftest's engine) would see nothing.
    Draining the queue first lets any item queued by an earlier test land
    in that test's own database instead of this one.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _make_tenant_key(slug):
    """Create a tenant + service key via the admin API.

    Returns (headers, tenant_id). Uses the default tenant's key flow
    only for setup; the tenant under test gets its own key.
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
    return {"X-MemoryBridge-Key": key.json()["api_key"]}, tenant_id


def _set_free_plan_limits(*, ops=None, memories=None):
    """Shrink the free plan in the test DB (same pattern as
    test_billing.test_ops_quota_returns_402_and_blocks_api)."""
    with TestingSessionLocal() as db:
        ensure_plans(db)
        free = db.query(Plan).filter(Plan.code == "free").one()
        if ops is not None:
            free.monthly_ops_limit = ops
        if memories is not None:
            free.max_memories = memories
        db.add(free)
        db.commit()


def _set_ops_used(tenant_id, n):
    """Force the tenant's current-period usage counter to ``n`` ops."""
    with TestingSessionLocal() as db:
        row = (
            db.query(UsageCounter)
            .filter(
                UsageCounter.tenant_id == tenant_id,
                UsageCounter.period_key == current_period_key(),
            )
            .first()
        )
        if row is None:
            row = UsageCounter(
                tenant_id=tenant_id, period_key=current_period_key(), ops_count=n
            )
            db.add(row)
        else:
            row.ops_count = n
        db.commit()


def _set_subscription_status(tenant_id, status):
    with TestingSessionLocal() as db:
        sub = (
            db.query(TenantSubscription)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .first()
        )
        assert sub is not None, "subscription must exist after a metered call"
        sub.status = status
        db.commit()


def _ops_used(headers):
    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200, status.text
    return status.json()["ops_used"]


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


def _new_user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store_one(headers, user_token, summary="402 probe memory"):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["session_token"]


# --- ops quota: store / recall / update -------------------------------------


def test_store_ops_quota_402_audits_once(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=2)
    headers, tenant_id = _make_tenant_key("402-store-ops")
    user_token = _new_user_token(headers)  # op 1 of 2
    _store_one(headers, user_token)  # op 2 of 2 — quota now exhausted

    blocked = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": "over the line"},
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "ops_quota_exceeded"

    rows = _audit_rows("memory.store", "ops_quota_exceeded")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == tenant_id
    assert row.actor_type == "service_key"
    assert row.resource_type == "memory"
    assert row.resource_id is None  # no session exists for a refused store
    _assert_no_secret_leak(
        rows, user_token, "over the line", headers["X-MemoryBridge-Key"]
    )


def test_recall_ops_quota_402_audits_once(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=1000)
    headers, tenant_id = _make_tenant_key("402-recall-ops")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)

    _set_ops_used(tenant_id, 1000)  # drive the tenant to its ops quota
    blocked = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "ops_quota_exceeded"

    rows = _audit_rows("memory.recall", "ops_quota_exceeded")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None  # session not resolved before metering
    _assert_no_secret_leak(rows, user_token, session_token)


def test_update_ops_quota_402_audits_once(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=1000)
    headers, tenant_id = _make_tenant_key("402-update-ops")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)

    _set_ops_used(tenant_id, 1000)
    blocked = client.put(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": session_token,
            "summary": "never lands",
        },
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "ops_quota_exceeded"

    rows = _audit_rows("memory.update", "ops_quota_exceeded")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, session_token, "never lands")


# --- memory quota + subscription --------------------------------------------


def test_store_memory_quota_402_audits_once(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=1000, memories=1)
    headers, tenant_id = _make_tenant_key("402-store-mem")
    user_token = _new_user_token(headers)
    _store_one(headers, user_token, summary="the only memory")

    blocked = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": "one too many"},
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "memory_quota_exceeded"

    rows = _audit_rows("memory.store", "memory_quota_exceeded")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, "one too many")


def test_store_subscription_inactive_402_audits_once(api_client):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("402-store-sub")
    user_token = _new_user_token(headers)  # creates the subscription (active)
    _set_subscription_status(tenant_id, "past_due")

    blocked = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": "billing lapsed"},
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "subscription_inactive"
    assert blocked.json()["detail"]["status"] == "past_due"

    rows = _audit_rows("memory.store", "subscription_inactive")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, "billing lapsed")


def test_recall_subscription_inactive_402_audits_once(api_client):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("402-recall-sub")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)
    _set_subscription_status(tenant_id, "canceled")

    blocked = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "subscription_inactive"

    rows = _audit_rows("memory.recall", "subscription_inactive")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    _assert_no_secret_leak(rows, user_token, session_token)


# --- token creation ----------------------------------------------------------


def test_token_creation_ops_quota_402_audits_once(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=2)
    headers, tenant_id = _make_tenant_key("402-token-ops")
    assert client.post("/v1/auth/token", json={}, headers=headers).status_code == 201
    assert client.post("/v1/auth/token", json={}, headers=headers).status_code == 201

    blocked = client.post("/v1/auth/token", json={}, headers=headers)
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "ops_quota_exceeded"

    # Same action string as the success row (auth.token_create).
    rows = _audit_rows("auth.token_create", "ops_quota_exceeded")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == tenant_id
    assert row.actor_type == "service_key"
    assert row.resource_type == "user"
    assert row.resource_id is None  # no user row exists for a refused token
    _assert_no_secret_leak(rows, headers["X-MemoryBridge-Key"])


def test_token_creation_subscription_inactive_402_audits_once(api_client):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("402-token-sub")
    assert client.post("/v1/auth/token", json={}, headers=headers).status_code == 201
    _set_subscription_status(tenant_id, "past_due")

    blocked = client.post("/v1/auth/token", json={}, headers=headers)
    assert blocked.status_code == 402
    assert blocked.json()["detail"]["error"] == "subscription_inactive"

    rows = _audit_rows("auth.token_create", "subscription_inactive")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "user"
    assert rows[0].resource_id is None


# --- metering semantics unchanged --------------------------------------------


def test_failed_402_does_not_burn_quota(api_client):
    _bind_conftest_db()
    _set_free_plan_limits(ops=2)
    headers, tenant_id = _make_tenant_key("402-no-burn")
    user_token = _new_user_token(headers)  # op 1
    _store_one(headers, user_token)  # op 2 — quota exhausted
    assert _ops_used(headers) == 2

    for _ in range(3):
        assert (
            client.post(
                "/v1/memory/store",
                json={"user_token": user_token, "summary": "refused"},
                headers=headers,
            ).status_code
            == 402
        )
    # Three refusals later the counter has not moved.
    assert _ops_used(headers) == 2

    rows = _audit_rows("memory.store", "ops_quota_exceeded")
    assert len(rows) == 3  # one row per refusal, none lost, none duplicated


def test_idempotent_replay_at_exhausted_quota_still_returns_original(api_client):
    """Replay check runs before enforce_and_meter: a retry at an
    exhausted quota still returns the ORIGINAL store response, burns no
    quota, and writes no 402 row (Q7 contract, unchanged by 402-AUDIT)."""
    _bind_conftest_db()
    _set_free_plan_limits(ops=1000)
    headers, tenant_id = _make_tenant_key("402-replay")
    user_token = _new_user_token(headers)
    payload = {"user_token": user_token, "summary": "replay me", "stage": "onboarding"}
    first = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "402-replay-key-001"},
    )
    assert first.status_code == 201, first.text

    _set_ops_used(tenant_id, 1000)  # quota exhausted after the original store
    replay = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "402-replay-key-001"},
    )
    assert replay.status_code == 201
    assert replay.json()["session_token"] == first.json()["session_token"]
    assert replay.json()["summary"] == "replay me"
    # The replay burned no quota: the counter still reads exactly the
    # value forced above (1000), not 1001.
    assert _ops_used(headers) == 1000

    assert _audit_rows("memory.store", "ops_quota_exceeded") == []
    # The replay itself is audited as duplicate (F1a/Q7), exactly once.
    assert len(_audit_rows("memory.store", "duplicate")) == 1


def test_delete_and_list_are_metered_and_402_at_quota(api_client):
    """Boundary documentation (PR-D): list/delete are metered like
    every other memory op, so at an exhausted ops quota they 402 —
    with the same ops_quota_exceeded audit row a refused store
    writes — and the refused delete removes nothing."""
    _bind_conftest_db()
    _set_free_plan_limits(ops=1000)
    headers, tenant_id = _make_tenant_key("402-metered")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)

    _set_ops_used(tenant_id, 1000)
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=headers
    )
    assert listed.status_code == 402
    assert listed.json()["detail"]["error"] == "ops_quota_exceeded"
    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert deleted.status_code == 402
    assert deleted.json()["detail"]["error"] == "ops_quota_exceeded"

    assert len(_audit_rows("memory.list", "ops_quota_exceeded")) == 1
    assert len(_audit_rows("memory.delete", "ops_quota_exceeded")) == 1
    # The refused ops burned no quota and the memory survived.
    assert _ops_used(headers) == 1000
    _set_ops_used(tenant_id, 0)
    recalled = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert recalled.status_code == 200
