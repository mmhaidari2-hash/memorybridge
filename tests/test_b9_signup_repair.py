"""B9-ADMIN (Phase B Wave 1, G9): signup validation + schema-drift
repair triggers + usage-counter race fallback.

- Reserved slug -> 400 and invalid email -> 400 (routers/billing.py
  :98, :100), direct route tests.
- Concurrent duplicate slug: two simultaneous signups, same slug ->
  1x201 + 1x409 (the round-2 race pattern, applied to signup).
- Drift-repair triggers (app/billing.py:66-76 ensure_plans and
  :300-308 enforce_and_meter): drop the plans / tenant_subscriptions
  table in a scratch file SQLite DB, call the signup / metering path,
  and assert repair() heals it and the request succeeds. The scratch
  DB is a real file DB (not conftest's in-memory engine) because
  repair() builds its own engine from DATABASE_URL — pointing
  DATABASE_URL at the same file is what makes the trigger heal the
  database the request is actually using.
- Usage-counter race fallback (app/billing.py:254-259): a direct
  unit test of _get_usage_for_update with a fault-injected insert
  race — a second session's row lands between the first session's
  empty lookup and its insert, so the insert raises IntegrityError
  and the fallback returns the winner's row.

Finding (not a test — the current code does not heal it): the drift
triggers only match missing-TABLE errors. A dropped COLUMN is not
healed through these paths on SQLite: enforce_and_meter's check
matches "no such table" / "does not exist" / "undefined" (a Postgres
UndefinedColumn class name), and a SQLite "no such column" matches
none of them, so it re-raises as a 500 even though repair() knows
how to add the column back (e.g. tenant_subscriptions.
last_stripe_event_ts). See b9-admin/REPORT.md.
"""

import threading

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app import audit as audit_module
from app.billing import _get_usage_for_update, current_period_key
from app.database import Base, get_db, set_session_factory
from app.models import Plan, Tenant, TenantSubscription, UsageCounter
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

RESERVED_SLUGS = ["admin", "default", "v1", "api", "billing"]
BAD_EMAILS = ["not-an-email", "ab@cd", "a@b@c.d", "a b@c.d", "@x.yz"]
# NOTE: all cases are >= 5 chars — shorter strings are rejected by the
# Pydantic schema (min_length=5) with 422 before the route's EMAIL_RE
# check ever runs, so they cannot pin the route-level 400.


# --- file-DB harness ----------------------------------------------------------


def _make_file_engine(db_path):
    """A throwaway file DB with per-connection sessions (NullPool) +
    WAL, mirroring test_memory_fix_pr's concurrent setup: each thread
    needs its own SQLite connection, so the suite's shared in-memory
    StaticPool engine would serialize all threads onto one connection
    and the race could never fire."""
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

    return engine


class _FileDb:
    """Rebind the app (get_db override + audit session factory) to a
    scratch file DB for one test, and restore conftest's bindings
    afterwards. Optionally point DATABASE_URL at the file so repair()
    heals this database, not a throwaway one."""

    def __init__(self, tmp_path, name, monkeypatch=None, *, repair_url=False):
        self.db_path = tmp_path / name
        self.engine = _make_file_engine(self.db_path)
        self.session_factory = sessionmaker(
            autocommit=False, autoflush=False, bind=self.engine
        )
        Base.metadata.create_all(bind=self.engine)
        self.monkeypatch = monkeypatch
        self.prev_override = app.dependency_overrides.get(get_db)
        self.repair_url = repair_url

    def __enter__(self):
        audit_module.flush_audit(timeout=5)

        def _override():
            db = self.session_factory()
            try:
                yield db
            finally:
                db.close()

        self._override = _override
        app.dependency_overrides[get_db] = _override
        set_session_factory(self.session_factory)
        if self.repair_url:
            self.monkeypatch.setenv("DATABASE_URL", f"sqlite:///{self.db_path}")
        return self

    def __exit__(self, *exc):
        audit_module.flush_audit(timeout=5)
        # The api_client fixture always binds conftest's override, so
        # restoring it (not whatever was bound before) is correct here.
        app.dependency_overrides[get_db] = override_get_db
        set_session_factory(TestingSessionLocal)
        self.engine.dispose()
        return False

    def tables(self):
        with self.engine.begin() as conn:
            return {
                r[0]
                for r in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                )
            }


def _signup_payload(slug, email="founder@example.com", plan_code="free"):
    return {
        "company_name": "G9 Co",
        "slug": slug,
        "email": email,
        "plan_code": plan_code,
    }


# --- signup validation --------------------------------------------------------


@pytest.mark.parametrize("slug", RESERVED_SLUGS)
def test_signup_reserved_slug_returns_400(api_client, slug):
    resp = client.post(
        "/v1/billing/signup", json=_signup_payload(slug), headers={}
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Slug is reserved"


@pytest.mark.parametrize("email", BAD_EMAILS)
def test_signup_invalid_email_returns_400(api_client, email):
    resp = client.post(
        "/v1/billing/signup",
        json=_signup_payload("g9-valid-slug", email=email),
        headers={},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Invalid email"


def test_signup_duplicate_slug_sequential_returns_409(api_client):
    """The non-racy half: a second signup for an existing slug 409s
    at the pre-check, before any Stripe/DB write."""
    first = client.post(
        "/v1/billing/signup", json=_signup_payload("g9-dup-seq"), headers={}
    )
    assert first.status_code == 201, first.text
    second = client.post(
        "/v1/billing/signup",
        json=_signup_payload("g9-dup-seq", email="other@example.com"),
        headers={},
    )
    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "Company slug already exists"


def test_signup_duplicate_slug_race_returns_one_201_one_409(api_client, tmp_path):
    """Two simultaneous signups, same slug: exactly one 201 and one
    409, and exactly one tenant row with that slug.

    The 409 may come from the pre-check (loser reads after the winner
    committed) or from the IntegrityError handler at
    routers/billing.py:173-175 (loser read before the winner committed
    and collided on the flush) — either way the observable contract is
    1x201 + 1x409 and no duplicate tenant."""
    with _FileDb(tmp_path, "race.sqlite3") as fdb:
        threads_n = 2
        barrier = threading.Barrier(threads_n, timeout=30)
        results = [None] * threads_n

        def _worker(idx):
            try:
                barrier.wait(timeout=30)
                local_client = TestClient(app, raise_server_exceptions=False)
                resp = local_client.post(
                    "/v1/billing/signup",
                    json=_signup_payload(
                        "g9-race-co",
                        email=f"founder{idx}@example.com",
                    ),
                )
                results[idx] = resp.status_code
            except Exception as exc:  # noqa: BLE001 - record thread failures
                results[idx] = f"{type(exc).__name__}: {exc}"

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in range(threads_n)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads), "signup thread hung"

        assert sorted(results) == [201, 409], f"expected 1x201 + 1x409: {results}"
        with fdb.session_factory() as db:
            assert (
                db.query(Tenant).filter(Tenant.slug == "g9-race-co").count() == 1
            )


# --- drift-repair triggers ----------------------------------------------------


def test_signup_heals_dropped_plans_table(api_client, tmp_path, monkeypatch):
    """Drop the plans table, then sign up: ensure_plans
    (app/billing.py:66-76) must trigger repair(), which recreates the
    table, and the signup succeeds. The drifted DB already had tables,
    so repair() must NOT stamp alembic_version (AGENTS.md rule 1)."""
    with _FileDb(tmp_path, "drift-plans.sqlite3", monkeypatch, repair_url=True) as fdb:
        with fdb.engine.begin() as conn:
            conn.execute(text("DROP TABLE plans"))
        assert "plans" not in fdb.tables()
        assert "alembic_version" not in fdb.tables()

        resp = client.post(
            "/v1/billing/signup", json=_signup_payload("g9-healed-plans"), headers={}
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["slug"] == "g9-healed-plans"
        assert resp.json()["api_key"].startswith("mbs_")

        assert "plans" in fdb.tables()
        assert "alembic_version" not in fdb.tables()  # never stamp a drifted DB
        with fdb.session_factory() as db:
            assert db.query(Plan).count() == 3
            assert (
                db.query(Tenant).filter(Tenant.slug == "g9-healed-plans").count()
                == 1
            )


def test_metering_heals_dropped_subscriptions_table(api_client, tmp_path, monkeypatch):
    """Drop tenant_subscriptions, then store a memory:
    enforce_and_meter (app/billing.py:300-308) must trigger repair(),
    which recreates the table, and the store succeeds on a freshly
    created subscription."""
    with _FileDb(
        tmp_path, "drift-subs.sqlite3", monkeypatch, repair_url=True
    ) as fdb:
        tenant = client.post(
            "/v1/admin/tenants",
            json={"name": "G9 Drift", "slug": "g9-drift-subs"},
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
            "/v1/auth/token", json={}, headers=headers
        ).json()["user_token"]

        with fdb.engine.begin() as conn:
            conn.execute(text("DROP TABLE tenant_subscriptions"))
        assert "tenant_subscriptions" not in fdb.tables()

        resp = client.post(
            "/v1/memory/store",
            json={"user_token": user_token, "summary": "healed metering"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

        assert "tenant_subscriptions" in fdb.tables()
        assert "alembic_version" not in fdb.tables()  # never stamp a drifted DB
        with fdb.session_factory() as db:
            assert (
                db.query(TenantSubscription)
                .filter(TenantSubscription.tenant_id == tenant_id)
                .count()
                == 1
            )


# --- usage-counter race fallback ----------------------------------------------


def test_get_usage_for_update_race_returns_winner_row(tmp_path):
    """Fault-injected race for app/billing.py:254-259: session A's
    empty lookup runs, then — before its insert flush — session B
    inserts the same (tenant, period) row and commits. A's insert
    raises IntegrityError inside the savepoint and the fallback
    returns B's row instead of 500ing."""
    db_path = tmp_path / "usage-race.sqlite3"
    engine = _make_file_engine(db_path)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    try:
        with factory() as db:
            tenant = Tenant(name="G9 Race", slug="g9-usage-race", status="active")
            db.add(tenant)
            db.commit()
            tenant_id = tenant.id
        period_key = current_period_key()

        db_a = factory()
        try:
            real_begin_nested = db_a.begin_nested
            fired = []

            def _begin_nested_once():
                if not fired:
                    fired.append(True)
                    # End A's read transaction so B's connection can
                    # write (a SHARED lock would block B's commit).
                    db_a.commit()
                    with factory() as db_b:
                        db_b.add(
                            UsageCounter(
                                tenant_id=tenant_id,
                                period_key=period_key,
                                ops_count=7,
                            )
                        )
                        db_b.commit()
                return real_begin_nested()

            db_a.begin_nested = _begin_nested_once  # noqa: B009 - intentional
            row = _get_usage_for_update(db_a, tenant_id, period_key)
            assert fired == [True], "the race was not injected"
            assert row is not None
            assert row.tenant_id == tenant_id
            assert row.period_key == period_key
            assert row.ops_count == 7  # the winner's row, not a fresh 0
        finally:
            db_a.close()

        with factory() as db:
            assert (
                db.query(UsageCounter)
                .filter(
                    UsageCounter.tenant_id == tenant_id,
                    UsageCounter.period_key == period_key,
                )
                .count()
                == 1
            )
    finally:
        engine.dispose()


def test_get_usage_for_update_creates_row_when_absent(tmp_path):
    """Control for the race test: with no injection, the first call
    creates the row at ops_count 0 and the second returns the same row."""
    db_path = tmp_path / "usage-happy.sqlite3"
    engine = _make_file_engine(db_path)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    try:
        with factory() as db:
            tenant = Tenant(name="G9 Happy", slug="g9-usage-happy", status="active")
            db.add(tenant)
            db.commit()
            tenant_id = tenant.id
        period_key = current_period_key()
        with factory() as db:
            first = _get_usage_for_update(db, tenant_id, period_key)
            assert first.ops_count == 0
            second = _get_usage_for_update(db, tenant_id, period_key)
            assert second.id == first.id
    finally:
        engine.dispose()
