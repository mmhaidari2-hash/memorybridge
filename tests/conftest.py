import base64
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVICE_API_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_API_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"
SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_API_KEY}
ADMIN_HEADERS = {"X-MemoryBridge-Admin-Key": ADMIN_API_KEY}

# --- Postgres test mode (B3, C-05/G16) -------------------------------------
# Default: in-memory SQLite, exactly as before. Opt in with
# MB_TEST_USE_POSTGRES=1 (+ optional MB_TEST_PG_URL, default below):
# the suite then runs against real Postgres and the schema is built by
# running `alembic upgrade head` — the migration chain is exercised —
# never by Base.metadata.create_all. A missing/unreachable server fails
# loudly here; the suite NEVER silently falls back to SQLite.
USE_POSTGRES = os.environ.get("MB_TEST_USE_POSTGRES") == "1"
DEFAULT_PG_URL = "postgresql://memorybridge:memorybridge@localhost:5432/memorybridge"
PG_URL = os.environ.get("MB_TEST_PG_URL", DEFAULT_PG_URL) if USE_POSTGRES else None

os.environ["DATABASE_URL"] = PG_URL if USE_POSTGRES else "sqlite://"
os.environ["ENCRYPTION_KEY"] = base64.b64encode(b"x" * 32).decode("ascii")
os.environ.pop("ENCRYPTION_KEYS", None)
os.environ.pop("ENCRYPTION_ACTIVE_VERSION", None)
os.environ["SERVICE_API_KEYS"] = SERVICE_API_KEY
os.environ["ADMIN_API_KEY"] = ADMIN_API_KEY
os.environ["TOKEN_HASH_PEPPER"] = base64.b64encode(b"p" * 32).decode("ascii")
os.environ["PAID_CHECKOUT_ENABLED"] = "true"
# Provable-memory receipts (DESIGN.md §8.1): a fixed test signing key so
# the existing suite keeps passing under the fail-closed store rule.
os.environ["MEMORYBRIDGE_RECEIPT_SIGNING_KEY"] = base64.b64encode(b"r" * 32).decode("ascii")
os.environ.pop("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", None)
os.environ.pop("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", None)
os.environ["RATE_LIMIT_REQUESTS"] = "1000"
os.environ["RATE_LIMIT_WINDOW_SECONDS"] = "60"

from app.config import clear_settings_cache
from app import audit as audit_module
from app.database import Base, get_db, set_session_factory
from app.auth_rate_limit import auth_fail_limiter
from app.metrics import metrics
from app.rate_limit import rate_limiter
from main import app

clear_settings_cache()


def _alembic_config():
    """Alembic config pointed at the Postgres test database.

    Deliberately file-less (no alembic.ini): migrations/env.py calls
    fileConfig() whenever a config file is present, and fileConfig()
    disables every pre-existing logger — including the app's
    memorybridge.* loggers and pytest's caplog capture — which broke
    every log-asserting test in PG mode. With no file, fileConfig() is
    skipped and the migration chain runs with identical DDL.
    """
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", "migrations")
    cfg.set_main_option("sqlalchemy.url", PG_URL)
    return cfg


def _alembic_upgrade_head() -> None:
    """Run the migration chain against the Postgres test database."""
    from alembic import command

    command.upgrade(_alembic_config(), "head")


def _pg_schema_problems(engine) -> list[str]:
    """Column-level comparison of the DB schema vs the current models.

    Same truthfulness check as scripts/backup.py::_schema_matches_models:
    a schema that provably equals the models may be stamped at head;
    anything else must fail loudly instead of being stamped.
    """
    insp = inspect(engine)
    actual_tables = set(insp.get_table_names())
    problems: list[str] = []
    for table in Base.metadata.tables.values():
        if table.name not in actual_tables:
            problems.append(f"missing table {table.name}")
            continue
        actual_cols = {c["name"] for c in insp.get_columns(table.name)}
        expected_cols = {c.name for c in table.columns}
        if actual_cols != expected_cols:
            problems.append(
                f"{table.name}: columns differ "
                f"(missing={sorted(expected_cols - actual_cols)} "
                f"extra={sorted(actual_cols - expected_cols)})"
            )
    return problems


def _reset_postgres_database() -> None:
    """Per-test reset in PG mode: truncate app tables, keep alembic_version.

    Also repairs a schema a previous test dropped: an empty database is
    rebuilt via `alembic upgrade head`; tables with no version row are
    stamped at head ONLY if the schema provably equals the current
    models — otherwise fail loudly instead of hiding drift.
    """
    # Drain the audit queue FIRST: queued audit rows reference tenants,
    # and Postgres enforces the audit_events -> tenants FK — truncating
    # tenants while rows are still queued makes the worker's insert fail
    # (5 retries, then the row is dropped and a later flush_audit
    # reports False). SQLite never enforced the FK, so this race was
    # invisible there. Best-effort: a False return just means the worker
    # dropped some rows; the truncate still proceeds.
    from app import audit as audit_module

    audit_module.flush_audit(timeout=10)

    tables = set(inspect(engine).get_table_names())
    if "alembic_version" not in tables:
        if not tables:
            # Empty database (e.g. a previous test dropped everything):
            # rebuild it through the migration chain.
            _alembic_upgrade_head()
        else:
            problems = _pg_schema_problems(engine)
            if problems:
                raise RuntimeError(
                    "Postgres test database has tables but no "
                    "alembic_version and its schema does not match the "
                    "current models: " + "; ".join(problems)
                )
            from alembic import command

            command.stamp(_alembic_config(), "head")
            _alembic_upgrade_head()  # no-op check
        tables = set(inspect(engine).get_table_names())
    app_tables = [t for t in Base.metadata.tables if t in tables]
    if app_tables:
        quoted = ", ".join(f'"{t}"' for t in app_tables)
        with engine.begin() as conn:
            conn.execute(
                text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")
            )


if USE_POSTGRES:
    # Fail loudly on a missing/unreachable server — never fall back to SQLite.
    _probe = create_engine(PG_URL, pool_pre_ping=True)
    try:
        with _probe.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        raise RuntimeError(
            "MB_TEST_USE_POSTGRES=1 but the Postgres server configured by "
            "MB_TEST_PG_URL is unreachable. Refusing to run the suite "
            "against SQLite instead — start Postgres (or point "
            "MB_TEST_PG_URL at a running server) or unset "
            f"MB_TEST_USE_POSTGRES. Underlying error: {exc}"
        ) from exc
    finally:
        _probe.dispose()
    # Build the schema through the migration chain, never create_all.
    _alembic_upgrade_head()
    engine = create_engine(PG_URL, pool_pre_ping=True)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
else:
    engine = create_engine(
        "sqlite://",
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


@pytest.fixture()
def api_client():
    # G18 (Phase B Wave 1): the metrics registry and the audit worker
    # are process-global, but this fixture used to reset only the two
    # rate limiters — correctness depended on individual files
    # restoring shared state in finally: blocks. Reset them here,
    # before every test, so no test can leak counted audit losses (or
    # any other counter) into an unrelated test:
    # 1. Drain the audit queue FIRST, into the previous test's tables —
    #    dropping/truncating the tables first would strand queued rows
    #    (or write them into the fresh tables). A False return (stuck
    #    worker) is non-fatal: the queue is bounded and the next test
    #    still starts from clean tables + a reset registry. (In PG mode
    #    _reset_postgres_database drains again before truncating.)
    audit_module.flush_audit(timeout=5)
    if USE_POSTGRES:
        _reset_postgres_database()
    else:
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
    rate_limiter.reset()
    auth_fail_limiter.reset()
    # 2. Reset the process-global metrics registry (re-seeds the
    #    audit-failure counter at 0.0, so "silent" still means a 0
    #    value, not an absent series).
    metrics.reset()
    # 3. Re-arm the audit worker's session factory: other modules
    #    rebind it to their own engines (see _bind_conftest_db in
    #    test_pool_audit_hardening.py / test_audit_shutdown_batch.py),
    #    and a forgotten restore used to send the next test's audit
    #    rows into the wrong database. The worker itself re-arms on
    #    demand (record_audit -> _ensure_worker; shutdown_audit clears
    #    the dead thread slot), so there is no explicit re-arm call —
    #    the factory rebind + queue drain above are the whole reset.
    set_session_factory(TestingSessionLocal)
    clear_settings_cache()
    app.dependency_overrides[get_db] = override_get_db
    return client


@pytest.fixture()
def db_session():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()
