"""O(1) memory counter + list/delete metering (PR-D).

Proves the counter invariant — ``tenant_subscriptions.memories_count``
always equals the tenant's ``memory_records`` row count (the old
``COUNT(*)`` quota definition; deletes are hard deletes) — across
store/update/delete/idempotent-replay sequences, at the free-plan
cap, and under concurrent stores. Also covers the new metering on
``POST /v1/memory/list`` and ``POST /v1/memory/delete`` (ops quota +
subscription checks, memory cap never blocks delete), the 0014
migration backfill/round-trip, the ensure_schema repair backfill,
and the JSON-restore counter recompute.
"""

import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.billing import current_period_key, ensure_plans, get_billing_snapshot
from app.config import clear_settings_cache
from app.database import Base, get_db, set_session_factory
from app.models import MemoryRecord, Plan, TenantSubscription, UsageCounter
from app.rate_limit import rate_limiter
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    PG_URL,
    SERVICE_HEADERS,
    USE_POSTGRES,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

MEMORY_QUOTA_MESSAGE = (
    "Stored memory quota exceeded. Reading and updating existing "
    "memories still works; upgrade your plan to store new memories."
)


# --- helpers ----------------------------------------------------------------


def _make_tenant_key(slug):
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


def _new_user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(headers, user_token, summary, **extra):
    return client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary, **extra},
        headers=headers,
    )


def _set_free_plan_limits(*, ops=None, memories=None):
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


def _counter(tenant_id):
    with TestingSessionLocal() as db:
        return (
            db.query(TenantSubscription.memories_count)
            .filter(TenantSubscription.tenant_id == tenant_id)
            .scalar()
        )


def _row_count(tenant_id):
    with TestingSessionLocal() as db:
        return (
            db.query(MemoryRecord)
            .filter(MemoryRecord.tenant_id == tenant_id)
            .count()
        )


def _assert_counter_matches(tenant_id, expected=None):
    counter = _counter(tenant_id)
    rows = _row_count(tenant_id)
    assert counter == rows, (
        f"counter drift: memories_count={counter} but "
        f"memory_records holds {rows} rows"
    )
    if expected is not None:
        assert counter == expected
    return counter


def _ops_used(headers):
    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200, status.text
    return status.json()["ops_used"]


# --- counter invariant across mixed sequences --------------------------------


def test_counter_matches_count_after_mixed_sequence(api_client):
    headers, tenant_id = _make_tenant_key("counter-mixed")
    user_token = _new_user_token(headers)

    tokens = []
    for i in range(3):
        resp = _store(headers, user_token, f"memory {i}")
        assert resp.status_code == 201, resp.text
        tokens.append(resp.json()["session_token"])
    _assert_counter_matches(tenant_id, 3)

    # Update changes content, never the counter.
    updated = client.post(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": tokens[0],
            "summary": "memory 0 revised",
            "stage": "revised",
        },
        headers=headers,
    )
    assert updated.status_code == 200, updated.text
    _assert_counter_matches(tenant_id, 3)

    # Idempotent store + replay: one row, one increment.
    payload = {"user_token": user_token, "summary": "idem memory"}
    first = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "counter-idem-001"},
    )
    assert first.status_code == 201, first.text
    replay = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "counter-idem-001"},
    )
    assert replay.status_code == 201, replay.text
    assert replay.json()["session_token"] == first.json()["session_token"]
    _assert_counter_matches(tenant_id, 4)

    # Delete decrements; a second delete of the same session 404s and
    # must not decrement again.
    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": tokens[1]},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    _assert_counter_matches(tenant_id, 3)
    again = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": tokens[1]},
        headers=headers,
    )
    assert again.status_code == 404
    _assert_counter_matches(tenant_id, 3)

    # The billing snapshot reports the counter.
    status = client.get("/v1/billing/status", headers=headers)
    assert status.status_code == 200
    assert status.json()["memories_used"] == 3
    assert status.json()["memories_remaining"] == status.json()["memories_limit"] - 3


def test_failed_store_does_not_increment(api_client):
    headers, tenant_id = _make_tenant_key("counter-conflict")
    user_token = _new_user_token(headers)
    first = _store(
        headers, user_token, "one", session_token="sess_counter_fixed_001"
    )
    assert first.status_code == 201, first.text
    _assert_counter_matches(tenant_id, 1)

    conflict = _store(
        headers, user_token, "two", session_token="sess_counter_fixed_001"
    )
    assert conflict.status_code == 409
    # The reservation rolled back with the failed insert.
    _assert_counter_matches(tenant_id, 1)


def test_idempotent_replay_does_not_increment(api_client):
    headers, tenant_id = _make_tenant_key("counter-replay")
    user_token = _new_user_token(headers)
    payload = {"user_token": user_token, "summary": "replay me"}
    for _ in range(3):
        resp = client.post(
            "/v1/memory/store",
            json=payload,
            headers={**headers, "Idempotency-Key": "counter-replay-001"},
        )
        assert resp.status_code == 201, resp.text
    _assert_counter_matches(tenant_id, 1)


# --- cap exactness ------------------------------------------------------------


def test_free_plan_cap_exactness(api_client):
    """Free plan: exactly 100 stores accepted, the 101st gets the
    exact pre-existing 402 body, and one delete frees a slot."""
    headers, tenant_id = _make_tenant_key("counter-cap")
    user_token = _new_user_token(headers)

    tokens = []
    for i in range(100):
        resp = _store(headers, user_token, f"cap memory {i}")
        assert resp.status_code == 201, f"store {i}: {resp.text}"
        tokens.append(resp.json()["session_token"])
    _assert_counter_matches(tenant_id, 100)

    blocked = _store(headers, user_token, "one too many")
    assert blocked.status_code == 402
    detail = blocked.json()["detail"]
    assert detail == {
        "error": "memory_quota_exceeded",
        "message": MEMORY_QUOTA_MESSAGE,
        "plan_code": "free",
        "memories_limit": 100,
        "memories_used": 100,
        "upgrade": "/v1/billing/checkout",
    }
    # The rejected store did not move the counter.
    _assert_counter_matches(tenant_id, 100)

    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": tokens[0]},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    _assert_counter_matches(tenant_id, 99)

    refill = _store(headers, user_token, "refill")
    assert refill.status_code == 201, refill.text
    _assert_counter_matches(tenant_id, 100)


# --- concurrency --------------------------------------------------------------


def _concurrent_engine(tmp_path):
    """Engine for the threaded cap test: real Postgres in PG mode,
    a WAL file DB in SQLite mode (the shared in-memory StaticPool
    engine would serialize every thread onto one connection)."""
    if USE_POSTGRES:
        return create_engine(
            PG_URL, pool_pre_ping=True, pool_size=40, max_overflow=10
        )
    db_path = tmp_path / "counter-concurrent.sqlite3"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    return engine


def test_concurrent_stores_respect_cap_exactly(api_client, tmp_path):
    """20 threads x 8 stores on a free tenant: exactly 100 accepted,
    the rest memory-quota 402s, final counter == 100 == COUNT(*)."""
    engine = _concurrent_engine(tmp_path)
    session_factory = sessionmaker(
        autocommit=False, autoflush=False, bind=engine
    )
    prev_override = app.dependency_overrides.get(get_db)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    set_session_factory(session_factory)
    try:
        with session_factory() as db:
            ensure_plans(db)
        setup_client = TestClient(app)
        tenant = setup_client.post(
            "/v1/admin/tenants",
            json={"name": "counter-conc", "slug": "counter-conc"},
            headers=ADMIN_HEADERS,
        )
        assert tenant.status_code == 201, tenant.text
        tenant_id = tenant.json()["id"]
        key = setup_client.post(
            f"/v1/admin/tenants/{tenant_id}/keys",
            json={"name": "production"},
            headers=ADMIN_HEADERS,
        )
        assert key.status_code == 201, key.text
        headers = {"X-MemoryBridge-Key": key.json()["api_key"]}
        user_token = setup_client.post(
            "/v1/auth/token", json={}, headers=headers
        ).json()["user_token"]
        rate_limiter.reset()

        threads_n, per_thread = 20, 8
        barrier = threading.Barrier(threads_n, timeout=60)
        results = [[] for _ in range(threads_n)]

        def _worker(idx):
            try:
                barrier.wait(timeout=60)
                local = TestClient(app, raise_server_exceptions=False)
                for j in range(per_thread):
                    payload = {
                        "user_token": user_token,
                        "session_token": f"sess-concurrent-{idx:02d}-{j:02d}-padding",
                        "summary": f"concurrent {idx}-{j}",
                    }
                    # Bounded client-style retry on a 500: on SQLite a
                    # lock-contention 500 means the transaction rolled
                    # back (nothing committed), so re-sending the same
                    # session_token is safe and cannot double-store.
                    # Postgres (the production target) needs no retry;
                    # a genuine 500 bug still surfaces once retries
                    # are exhausted.
                    resp = None
                    for _attempt in range(6):
                        resp = local.post(
                            "/v1/memory/store", json=payload, headers=headers
                        )
                        if resp.status_code != 500:
                            break
                    error = None
                    if resp.status_code == 402:
                        error = resp.json()["detail"]["error"]
                    results[idx].append((resp.status_code, error))
            except Exception as exc:  # noqa: BLE001 - surface as a result
                results[idx].append((f"{type(exc).__name__}: {exc}", None))

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in range(threads_n)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        assert not any(t.is_alive() for t in threads), "store thread hung"

        flat = [item for per in results for item in per]
        accepted = [s for s, _ in flat if s == 201]
        rejected = [(s, e) for s, e in flat if s == 402]
        other = [(s, e) for s, e in flat if s not in (201, 402)]
        assert other == [], f"unexpected statuses: {other}"
        assert len(accepted) == 100, f"accepted={len(accepted)}"
        assert len(rejected) == threads_n * per_thread - 100
        assert all(e == "memory_quota_exceeded" for _, e in rejected)

        with session_factory() as db:
            counter = (
                db.query(TenantSubscription.memories_count)
                .filter(TenantSubscription.tenant_id == tenant_id)
                .scalar()
            )
            rows = (
                db.query(MemoryRecord)
                .filter(MemoryRecord.tenant_id == tenant_id)
                .count()
            )
            snap = get_billing_snapshot(db, tenant_id)
        assert counter == 100
        assert rows == 100
        assert snap["memories_used"] == 100
    finally:
        if prev_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_override
        set_session_factory(TestingSessionLocal)
        engine.dispose()


# --- list/delete metering -----------------------------------------------------


def test_list_and_delete_consume_ops(api_client):
    headers, tenant_id = _make_tenant_key("counter-metered")
    user_token = _new_user_token(headers)
    stored = _store(headers, user_token, "metered memory")
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    before = _ops_used(headers)
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=headers
    )
    assert listed.status_code == 200, listed.text
    assert _ops_used(headers) == before + 1

    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    assert _ops_used(headers) == before + 2
    _assert_counter_matches(tenant_id, 0)


def test_list_and_delete_ops_quota_exceeded_402(api_client):
    _set_free_plan_limits(ops=1000)
    headers, tenant_id = _make_tenant_key("counter-ops402")
    user_token = _new_user_token(headers)
    stored = _store(headers, user_token, "quota memory")
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    _set_ops_used(tenant_id, 1000)
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=headers
    )
    assert listed.status_code == 402
    detail = listed.json()["detail"]
    assert detail == {
        "error": "ops_quota_exceeded",
        "message": "Monthly API operation quota exceeded. Upgrade your plan.",
        "plan_code": "free",
        "ops_limit": 1000,
        "ops_used": 1000,
        "upgrade": "/v1/billing/checkout",
    }

    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert deleted.status_code == 402
    assert deleted.json()["detail"]["error"] == "ops_quota_exceeded"
    # Refused ops burned nothing and deleted nothing.
    assert _ops_used(headers) == 1000
    _assert_counter_matches(tenant_id, 1)


def test_delete_at_memory_cap_succeeds(api_client):
    _set_free_plan_limits(memories=2)
    headers, tenant_id = _make_tenant_key("counter-capdelete")
    user_token = _new_user_token(headers)
    tokens = []
    for i in range(2):
        resp = _store(headers, user_token, f"capped {i}")
        assert resp.status_code == 201, resp.text
        tokens.append(resp.json()["session_token"])
    assert _store(headers, user_token, "over cap").status_code == 402

    # At the cap, delete still works (ops permitting) and frees a slot.
    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": tokens[0]},
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    _assert_counter_matches(tenant_id, 1)
    assert _store(headers, user_token, "fits now").status_code == 201
    _assert_counter_matches(tenant_id, 2)


def test_list_and_delete_inactive_subscription_402(api_client):
    headers, tenant_id = _make_tenant_key("counter-inactive")
    user_token = _new_user_token(headers)
    stored = _store(headers, user_token, "inactive memory")
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    _set_subscription_status(tenant_id, "past_due")
    expected_detail = {
        "error": "subscription_inactive",
        "message": "Subscription is not active. Update billing to continue.",
        "status": "past_due",
    }
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=headers
    )
    assert listed.status_code == 402
    assert listed.json()["detail"] == expected_detail

    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert deleted.status_code == 402
    assert deleted.json()["detail"] == expected_detail
    # The refused delete removed nothing.
    _assert_counter_matches(tenant_id, 1)

    # Same shape store produces for this tenant (mirror check).
    blocked_store = _store(headers, user_token, "blocked")
    assert blocked_store.status_code == 402
    assert blocked_store.json()["detail"] == expected_detail


def test_suspended_tenant_list_delete_403_unchanged(api_client):
    """Suspended tenant: the auth layer rejects before metering, so
    list/delete return exactly what recall returns (403)."""
    user_token = _new_user_token(SERVICE_HEADERS)
    stored = _store(SERVICE_HEADERS, user_token, "suspend me")
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    from app.models import Tenant

    with TestingSessionLocal() as db:
        tenant_id = db.query(Tenant).filter(Tenant.slug == "default").one().id
    suspended = client.post(
        f"/v1/admin/tenants/{tenant_id}/suspend", headers=ADMIN_HEADERS
    )
    assert suspended.status_code == 200, suspended.text

    recall = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )
    assert recall.status_code == 403

    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=SERVICE_HEADERS
    )
    assert listed.status_code == 403
    assert listed.json() == recall.json()

    deleted = client.post(
        "/v1/memory/delete",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )
    assert deleted.status_code == 403
    assert deleted.json() == recall.json()
    # Nothing was deleted behind the 403.
    _assert_counter_matches(tenant_id, 1)


# --- migration 0014 -----------------------------------------------------------


def _alembic_config(sqlalchemy_url):
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url)
    return cfg


def _head_revision():
    cfg = Config(str(REPO_ROOT / "alembic.ini"))
    return ScriptDirectory.from_config(cfg).get_current_head()


def _seed_at_0013(engine):
    """Two tenants at the 0013 schema: t1 with 3 memories, t2 with 0."""
    stamp = "2026-12-07 00:00:00"
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO plans (id, code, name, monthly_price_cents, "
                "currency, monthly_ops_limit, max_memories, is_public, "
                "created_at) VALUES ('plan-1', 'free', 'Free', 0, 'usd', "
                "1000, 100, 1, :ts)"
            ),
            {"ts": stamp},
        )
        for tid in ("t1", "t2"):
            conn.execute(
                text(
                    "INSERT INTO tenants (id, name, slug, status, "
                    "created_at) VALUES (:id, :id, :id, 'active', :ts)"
                ),
                {"id": tid, "ts": stamp},
            )
            conn.execute(
                text(
                    "INSERT INTO tenant_subscriptions (id, tenant_id, "
                    "plan_id, status, current_period_start, "
                    "last_stripe_event_ts, created_at, updated_at) "
                    "VALUES (:sid, :tid, 'plan-1', 'active', :ts, 0, "
                    ":ts, :ts)"
                ),
                {"sid": f"sub-{tid}", "tid": tid, "ts": stamp},
            )
            conn.execute(
                text(
                    "INSERT INTO users (id, tenant_id, user_token_hash, "
                    "created_at) VALUES (:uid, :tid, :hash, :ts)"
                ),
                {"uid": f"u-{tid}", "tid": tid, "hash": "a" * 64, "ts": stamp},
            )
        for i in range(3):
            conn.execute(
                text(
                    "INSERT INTO memory_records (id, tenant_id, user_id, "
                    "session_token_hash, encrypted_content, key_version, "
                    "created_at, updated_at) VALUES (:id, 't1', 'u-t1', "
                    ":hash, 'ciphertext', 1, :ts, :ts)"
                ),
                {"id": f"m-{i}", "hash": f"{i:064d}", "ts": stamp},
            )


def _counters_by_tenant(engine):
    with engine.connect() as conn:
        return {
            row[0]: row[1]
            for row in conn.execute(
                text(
                    "SELECT tenant_id, memories_count "
                    "FROM tenant_subscriptions"
                )
            )
        }


def test_migration_0014_backfill_and_round_trip(monkeypatch, tmp_path, api_client):
    db_path = tmp_path / "counter-migration.db"
    url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", url)
    clear_settings_cache()
    cfg = _alembic_config(url)

    command.upgrade(cfg, "0013_webhook_inbox_retry")
    engine = create_engine(url)
    _seed_at_0013(engine)

    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    # Head moves as migrations land (0015 at time of writing); the
    # round-trip below still proves 0014 by downgrading past it.
    assert version == _head_revision()
    columns = {
        c["name"]: c
        for c in inspect(engine).get_columns("tenant_subscriptions")
    }
    assert "memories_count" in columns
    assert columns["memories_count"]["nullable"] is False
    # Migration 0015 also seeds the internal founder tenant (count 0).
    with engine.connect() as conn:
        founder_id = conn.execute(
            text("SELECT id FROM tenants WHERE slug = 'mahdi-doodombeh-dogfood'")
        ).scalar_one()
    assert _counters_by_tenant(engine) == {"t1": 3, "t2": 0, founder_id: 0}

    command.downgrade(cfg, "0013_webhook_inbox_retry")
    remaining = {
        c["name"] for c in inspect(engine).get_columns("tenant_subscriptions")
    }
    assert "memories_count" not in remaining

    # Round-trip: re-upgrade backfills from the surviving rows again
    # (and 0015 re-seeds the founder tenant, with a fresh id).
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        founder_id = conn.execute(
            text("SELECT id FROM tenants WHERE slug = 'mahdi-doodombeh-dogfood'")
        ).scalar_one()
    assert _counters_by_tenant(engine) == {"t1": 3, "t2": 0, founder_id: 0}
    engine.dispose()


@pytest.mark.skipif(
    not USE_POSTGRES, reason="needs MB_TEST_USE_POSTGRES=1 (opt-in Postgres test)"
)
def test_pg_counter_column_at_head(api_client):
    """PG mode: conftest built this DB via `alembic upgrade head`, so
    memories_count exists, is NOT NULL, and tracks store/delete."""
    engine = create_engine(PG_URL)
    columns = {
        c["name"]: c
        for c in inspect(engine).get_columns("tenant_subscriptions")
    }
    assert "memories_count" in columns
    assert columns["memories_count"]["nullable"] is False
    engine.dispose()

    headers, tenant_id = _make_tenant_key("counter-pg")
    user_token = _new_user_token(headers)
    stored = _store(headers, user_token, "pg memory")
    assert stored.status_code == 201, stored.text
    _assert_counter_matches(tenant_id, 1)
    deleted = client.post(
        "/v1/memory/delete",
        json={
            "user_token": user_token,
            "session_token": stored.json()["session_token"],
        },
        headers=headers,
    )
    assert deleted.status_code == 200, deleted.text
    _assert_counter_matches(tenant_id, 0)


# --- ensure_schema repair backfill --------------------------------------------


def test_repair_backfills_memories_count(tmp_path, monkeypatch):
    """Drifted DB (subscriptions + memories, no counter column):
    repair() adds the column AND backfills it, without stamping."""
    db_path = tmp_path / "drifted.db"
    engine = create_engine(f"sqlite:///{db_path}")
    stamp = "2026-12-07 00:00:00"
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE tenants (id VARCHAR NOT NULL PRIMARY KEY, "
                "name VARCHAR(200) NOT NULL, slug VARCHAR(100) NOT NULL, "
                "status VARCHAR(32) NOT NULL, created_at TIMESTAMP NOT "
                "NULL, deleted_at TIMESTAMP)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE tenant_subscriptions (id VARCHAR NOT NULL "
                "PRIMARY KEY, tenant_id VARCHAR NOT NULL, plan_id "
                "VARCHAR NOT NULL, status VARCHAR(32) NOT NULL, "
                "current_period_start TIMESTAMP NOT NULL, "
                "last_stripe_event_ts INTEGER NOT NULL DEFAULT 0, "
                "created_at TIMESTAMP NOT NULL, updated_at TIMESTAMP "
                "NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE memory_records (id VARCHAR NOT NULL "
                "PRIMARY KEY, tenant_id VARCHAR NOT NULL, user_id "
                "VARCHAR NOT NULL, session_token_hash VARCHAR(64) NOT "
                "NULL, encrypted_content TEXT NOT NULL, key_version "
                "INTEGER NOT NULL DEFAULT 1)"
            )
        )
        for tid in ("t1", "t2"):
            conn.execute(
                text(
                    "INSERT INTO tenants VALUES (:id, :id, :id, "
                    "'active', :ts, NULL)"
                ),
                {"id": tid, "ts": stamp},
            )
            conn.execute(
                text(
                    "INSERT INTO tenant_subscriptions VALUES (:sid, "
                    ":tid, 'plan-1', 'active', :ts, 0, :ts, :ts)"
                ),
                {"sid": f"sub-{tid}", "tid": tid, "ts": stamp},
            )
        for i in range(4):
            conn.execute(
                text(
                    "INSERT INTO memory_records VALUES (:id, 't1', "
                    "'u1', :hash, 'ciphertext', 1)"
                ),
                {"id": f"m-{i}", "hash": f"{i:064d}"},
            )
        conn.execute(
            text(
                "INSERT INTO memory_records VALUES ('m-t2', 't2', 'u2', "
                ":hash, 'ciphertext', 1)"
            ),
            {"hash": "f" * 64},
        )
    engine.dispose()

    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    from scripts.ensure_schema import repair

    repair()

    engine = create_engine(f"sqlite:///{db_path}")
    columns = {
        c["name"] for c in inspect(engine).get_columns("tenant_subscriptions")
    }
    assert "memories_count" in columns
    assert _counters_by_tenant(engine) == {"t1": 4, "t2": 1}
    # The DB already had tables: repair must not stamp it.
    assert "alembic_version" not in inspect(engine).get_table_names()
    engine.dispose()


# --- JSON restore recompute ---------------------------------------------------


def test_json_restore_recomputes_counter(tmp_path):
    """A pre-0014 dump (no memories_count key) restores with the
    counter recomputed from the restored memory rows."""
    from sqlalchemy.orm import Session

    from app import models
    from scripts.backup import json_backup, json_restore

    src = tmp_path / "src.db"
    src_engine = create_engine(f"sqlite:///{src}")
    Base.metadata.create_all(bind=src_engine)
    with Session(src_engine) as session:
        session.add_all(
            [
                models.Plan(
                    id="plan-1", code="free", name="Free",
                    monthly_price_cents=0, monthly_ops_limit=1000,
                    max_memories=100,
                ),
                models.Tenant(
                    id="tenant-1", name="Acme", slug="acme", status="active"
                ),
                models.User(
                    id="user-1", tenant_id="tenant-1",
                    user_token_hash="a" * 64,
                ),
                models.TenantSubscription(
                    id="sub-1", tenant_id="tenant-1", plan_id="plan-1",
                    status="active",
                ),
                models.MemoryRecord(
                    id="mem-1", tenant_id="tenant-1", user_id="user-1",
                    session_token_hash="c" * 64,
                    encrypted_content="ciphertext-1", key_version=1,
                ),
                models.MemoryRecord(
                    id="mem-2", tenant_id="tenant-1", user_id="user-1",
                    session_token_hash="d" * 64,
                    encrypted_content="ciphertext-2", key_version=1,
                ),
            ]
        )
        session.commit()
    src_engine.dispose()

    dump = tmp_path / "dump.json"
    json_backup(f"sqlite:///{src}", dump)
    # Simulate a pre-0014 dump: strip the counter from the payload.
    payload = json.loads(dump.read_text())
    for row in payload["tables"]["tenant_subscriptions"]:
        row.pop("memories_count", None)
    dump.write_text(json.dumps(payload))

    target = tmp_path / "restored.db"
    json_restore(dump, f"sqlite:///{target}", force=False)

    engine = create_engine(f"sqlite:///{target}")
    assert _counters_by_tenant(engine) == {"tenant-1": 2}
    engine.dispose()
