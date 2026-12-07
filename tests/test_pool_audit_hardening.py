"""Regression tests: pool hardening from the hard test (1 Dec 2026).

Q1 — the pool collapsed at 15 concurrent requests with SQLAlchemy's
defaults (size 5, overflow 10, timeout 30s). The engine must now carry
explicit sizing on PostgreSQL, while SQLite (the test suite's engine)
keeps its defaults exactly.

Q2 — audit was the first casualty under load: ``record_audit`` ran
synchronously on the response path, waited the full pool timeout for a
second connection, failed, and only logged an ERROR — every "successful"
response took ~30s with no audit row (56 rows lost in the sweep).
Audit writes now go through a background queue with retries; a store
must still succeed fast when the audit write cannot get a connection,
and the row must still land once the database is reachable again.

Q3 — pool exhaustion used to burn the whole pool timeout and surface as
a 500. It must now fail fast as a 503 with a Retry-After header.

Q4 — ``/metrics`` must expose the pool status as gauges.
"""

import os
import re
import tempfile
import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool

import app.database as db_module
from app import audit as audit_module
from app.database import POOL_MAX_OVERFLOW, POOL_SIZE, POOL_TIMEOUT_SECONDS, Base, get_db, set_session_factory
from app.metrics import metrics
from app.models import AuditEvent
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    USE_POSTGRES,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    engine,
    override_get_db,
)


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Other test modules rebind the shared session factory to their own
    engines at import/reset time, and conftest's ``api_client`` fixture
    does not rebind it — so without this, the background audit worker
    would write into whichever module's database was bound last and this
    file's assertions (which query conftest's engine) would see nothing.
    Draining the queue first lets any item queued by an earlier test land
    in that test's own database instead of this one.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _store_payload():
    return {
        "user_token": "q2-user-token-123456",
        "session_token": "q2-session-token-123",
        "stage": "onboarding",
        "summary": "hardening probe",
    }


# --- Q1: explicit pool sizing, PostgreSQL only ---------------------------


def test_pool_kwargs_apply_only_to_postgresql():
    assert db_module._pool_kwargs("postgresql://user:pass@host/db") == {
        "pool_size": POOL_SIZE,
        "max_overflow": POOL_MAX_OVERFLOW,
        "pool_timeout": POOL_TIMEOUT_SECONDS,
    }
    assert db_module._pool_kwargs("postgresql+psycopg2://user@host/db") == {
        "pool_size": POOL_SIZE,
        "max_overflow": POOL_MAX_OVERFLOW,
        "pool_timeout": POOL_TIMEOUT_SECONDS,
    }
    # SQLite (the test engine) must keep SQLAlchemy's defaults exactly.
    assert db_module._pool_kwargs("sqlite://") == {}
    assert db_module._pool_kwargs("sqlite:////tmp/mb.db") == {}


def test_postgres_engine_pool_has_explicit_sizing():
    pg_engine = create_engine(
        "postgresql://user:pass@localhost/db",
        pool_pre_ping=True,
        **db_module._pool_kwargs("postgresql://user:pass@localhost/db"),
    )
    try:
        assert pg_engine.pool.size() == 20
        assert pg_engine.pool.timeout() == 3
        assert pg_engine.pool._max_overflow == 20
    finally:
        pg_engine.dispose()


# --- Q2: audit off the response path --------------------------------------


def test_audit_write_failure_does_not_block_or_fail_response(api_client, monkeypatch):
    """Simulated pool pressure on the audit write: the store must still
    return 201 fast, and the audit row must land once the DB is back."""
    _bind_conftest_db()

    def _raise_timeout(*_args, **_kwargs):
        raise PoolTimeoutError("simulated pool exhaustion", None, None)

    monkeypatch.setattr(db_module, "create_session", _raise_timeout)

    started = time.monotonic()
    response = client.post(
        "/v1/memory/store", json=_store_payload(), headers=SERVICE_HEADERS
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 201
    # G17 (Phase B Wave 1): bound loosened 5s -> 10s. The Q2 bug waited
    # the full pool timeout (~30s) on the response path; 10s still
    # catches a 30s wait with 3x headroom, while a loaded shared host
    # no longer flakes a test whose healthy path is well under a second.
    assert elapsed < 10

    # While the audit write cannot reach the DB, no row lands yet.
    with TestingSessionLocal() as db:
        assert (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "memory.store")
            .count()
            == 0
        )

    # Database reachable again: the queued row must land (background
    # worker retries), with the same fields as a synchronous write.
    monkeypatch.undo()
    assert audit_module.flush_audit(timeout=15) is True
    with TestingSessionLocal() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "memory.store")
            .all()
        )
        assert len(rows) == 1
        assert rows[0].outcome == "success"
        assert rows[0].resource_type == "memory"
        assert rows[0].actor_type == "service_key"

    # Nothing was permanently lost, so the failure counter stays at 0.
    # (Polish Low (b), 1 Dec 2026: the counter is seeded at 0 at startup,
    # so it is visible in /metrics from boot — "silent" now means a 0
    # value, not an absent series. This assertion was updated from
    # `not in render` to an explicit == 0 check for that reason; it
    # still fails if any row is permanently lost.)
    rendered = metrics.render_prometheus()
    match = re.search(
        r"memorybridge_audit_write_failures_total (\d+(?:\.\d+)?)", rendered
    )
    assert match is not None, rendered
    assert float(match.group(1)) == 0.0


def test_audit_rows_land_in_normal_flow(api_client):
    _bind_conftest_db()
    response = client.post(
        "/v1/memory/store", json=_store_payload(), headers=SERVICE_HEADERS
    )
    assert response.status_code == 201
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        assert (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "memory.store")
            .count()
            == 1
        )


# --- Q3: pool exhaustion fails fast with 503 + Retry-After ----------------


def test_pool_exhaustion_returns_fast_503(api_client):
    """One-connection pool, connection held open: the first DB query in
    auth must surface as a fast 503 with Retry-After, not a 500 after
    the pool timeout."""
    _bind_conftest_db()
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    tiny_engine = create_engine(
        f"sqlite:///{tmp.name}",
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.1,
    )
    Base.metadata.create_all(bind=tiny_engine)
    TinySessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=tiny_engine
    )

    def override_tiny_db():
        db = TinySessionLocal()
        try:
            yield db
        finally:
            db.close()

    holder = tiny_engine.connect()  # exhausts the only connection
    set_session_factory(TinySessionLocal)
    app.dependency_overrides[get_db] = override_tiny_db
    try:
        started = time.monotonic()
        response = client.post(
            "/v1/memory/store", json=_store_payload(), headers=SERVICE_HEADERS
        )
        elapsed = time.monotonic() - started
    finally:
        holder.close()
        set_session_factory(TestingSessionLocal)
        app.dependency_overrides[get_db] = override_get_db
        tiny_engine.dispose()
        os.unlink(tmp.name)

    assert response.status_code == 503
    assert response.headers.get("Retry-After") == str(POOL_TIMEOUT_SECONDS)
    # G17 (Phase B Wave 1): bound loosened 5s -> 10s. The Q3 bug burned
    # the full pool timeout (30s, stacking to ~94s p99 under load);
    # 10s still catches it with 3x headroom. The mechanism is pinned
    # separately by the 503 + Retry-After assertions above.
    # Fail fast: the old behaviour burned the full pool timeout (30s).
    assert elapsed < 10


# --- Q4: pool gauges in /metrics ------------------------------------------


def test_metrics_exposes_pool_gauges(api_client, monkeypatch):
    """With a QueuePool engine (file SQLite here; PostgreSQL in prod),
    /metrics must report pool size / checked-in / checked-out / overflow."""
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    gauge_engine = create_engine(
        f"sqlite:///{tmp.name}",
        poolclass=QueuePool,
        pool_size=5,
        max_overflow=10,
        pool_timeout=3,
    )
    monkeypatch.setattr(db_module, "engine", gauge_engine)
    try:
        # PR-B: /metrics requires the admin key; gauges unchanged.
        response = client.get("/metrics", headers=ADMIN_HEADERS)
    finally:
        gauge_engine.dispose()
        os.unlink(tmp.name)

    assert response.status_code == 200
    assert "memorybridge_db_pool_size 5" in response.text
    assert "memorybridge_db_pool_checked_in 0" in response.text
    assert "memorybridge_db_pool_checked_out 0" in response.text
    # Idle pool: no overflow connections in use (QueuePool.overflow() is
    # signed, so the gauge clamps it at 0 — see app/metrics.py).
    assert "memorybridge_db_pool_overflow 0" in response.text


def test_metrics_without_pool_gauges_for_static_pool(api_client):
    """The in-memory SQLite test engine (StaticPool) has no pool to
    report; /metrics must stay 200 and simply omit the gauges.

    SQLite-only: in PG mode the test engine is a real Postgres
    QueuePool (size 20), so the gauges are present by design — that
    case is covered by test_postgres_engine_pool_has_explicit_sizing.
    """
    if USE_POSTGRES:
        pytest.skip("SQLite StaticPool only; PG mode uses a QueuePool")
    response = client.get("/metrics", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    assert "memorybridge_db_pool_size" not in response.text
