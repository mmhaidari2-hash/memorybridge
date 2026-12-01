"""Regression test for performance-audit bug B1 (six-month audit, §5).

Concurrent first-of-month ``GET /v1/billing/status`` calls on a fresh
tenant used to 500 with ``UniqueViolation: uq_usage_tenant_period``:
two requests both found no ``usage_counters`` row for the month and
both INSERTed. ``app/billing.py::_get_usage`` (read path behind
``get_billing_snapshot``) had no savepoint/retry, unlike
``_get_usage_for_update`` (metered path), which already handles the race.

The test fires 10 threads at ``/v1/billing/status`` on a tenant whose
subscription already exists but which has no usage row yet, and repeats
the burst for 5 fresh months (usage row deleted between rounds).
Every call must return 200 and exactly one usage row must exist after
each round.

Setup notes: each thread needs its own SQLite connection, so this test
uses a throwaway file DB with ``NullPool`` + WAL (the suite's shared
in-memory ``StaticPool`` engine would serialize all threads onto one
connection and the race could never fire). The subscription is created
up-front so the only INSERT racing is the usage row itself
(``tenant_subscriptions.tenant_id`` is also unique).
"""

import os
import threading

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}

os.environ.setdefault("SERVICE_API_KEYS", SERVICE_API_KEY)
os.environ.setdefault("ADMIN_API_KEY", ADMIN_API_KEY)

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.billing import current_period_key, ensure_plans
from app.bootstrap import ensure_default_tenant
from app.database import Base, get_db
from app.models import UsageCounter
from app.rate_limit import rate_limiter
from main import app

THREADS = 10
ROUNDS = 5


def _burst(session_factory, tenant_id):
    """One 10-thread burst of billing/status on a usage-less tenant.

    Returns the list of (status_code, ops_used) per thread.
    """
    barrier = threading.Barrier(THREADS, timeout=30)
    results = [None] * THREADS

    def _worker(idx):
        try:
            barrier.wait(timeout=30)
            # raise_server_exceptions=False so a server-side 500 surfaces
            # as a 500 response here, exactly as a real client would see it
            # (default True would re-raise the IntegrityError in-thread).
            client = TestClient(app, raise_server_exceptions=False)
            resp = client.get("/v1/billing/status", headers=SERVICE_HEADERS)
            if resp.status_code == 200:
                results[idx] = (200, resp.json().get("ops_used"))
            else:
                # e.g. 500 with a plain-text body — record the status itself
                results[idx] = (resp.status_code, None)
        except Exception as exc:  # noqa: BLE001 - record thread failures as results
            results[idx] = (f"{type(exc).__name__}: {exc}", None)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "billing/status thread hung"
    return results


def test_concurrent_first_of_month_billing_status(tmp_path):
    db_path = tmp_path / "b1.sqlite3"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    prev_override = app.dependency_overrides.get(get_db)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with session_factory() as db:
            ensure_plans(db)
            tenant = ensure_default_tenant(db)
            tenant_id = tenant.id
            assert (
                db.query(UsageCounter)
                .filter(
                    UsageCounter.tenant_id == tenant_id,
                    UsageCounter.period_key == current_period_key(),
                )
                .count()
                == 0
            ), "setup must start with no usage row for the month"
        rate_limiter.reset()

        for round_no in range(ROUNDS):
            results = _burst(session_factory, tenant_id)
            assert results == [(200, 0)] * THREADS, (
                f"round {round_no}: concurrent first-of-month billing/status "
                f"must all return 200 with ops_used 0, got {results}"
            )
            with session_factory() as db:
                rows = (
                    db.query(UsageCounter)
                    .filter(
                        UsageCounter.tenant_id == tenant_id,
                        UsageCounter.period_key == current_period_key(),
                    )
                    .all()
                )
            assert len(rows) == 1, (
                f"round {round_no}: exactly one usage row must exist, "
                f"found {len(rows)}"
            )
            # Fresh month again for the next round.
            with session_factory() as db:
                db.query(UsageCounter).filter(
                    UsageCounter.tenant_id == tenant_id
                ).delete()
                db.commit()
    finally:
        if prev_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_override
        engine.dispose()
