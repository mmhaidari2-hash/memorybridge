"""repair() against a drifted Postgres database — the never-stamp rule.

PG counterpart of tests/test_schema_repair.py (SQLite tmp files).
Opt-in: runs only in PG mode (MB_TEST_USE_POSTGRES=1); skipped
otherwise. Uses the shared Postgres test database (MB_TEST_PG_URL) and
restores it afterwards: the drift is healed by repair() itself, and
alembic_version is put back to its pre-test value in a finally block,
so later tests still see a complete schema at head.
"""

import pytest
from sqlalchemy import create_engine, inspect, text

from tests.conftest import PG_URL, USE_POSTGRES

pg_only = pytest.mark.skipif(
    not USE_POSTGRES,
    reason="needs MB_TEST_USE_POSTGRES=1 (opt-in Postgres test)",
)


def _version(engine) -> str | None:
    if "alembic_version" not in inspect(engine).get_table_names():
        return None
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one_or_none()


def _restore_version(engine, version: str | None) -> None:
    """Put the DB back the way the test found it: complete schema at head."""
    # Recreate anything still missing (no-op when repair() already healed it).
    from app.database import Base

    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM alembic_version"))
        if version is not None:
            conn.execute(
                text("INSERT INTO alembic_version (version_num) VALUES (:rev)"),
                {"rev": version},
            )


@pg_only
def test_repair_on_drifted_postgres_heals_but_never_stamps(monkeypatch):
    """Drifted PG DB: repair() heals missing tables/columns, never stamps.

    Mirrors test_repair_never_stamps_a_database_that_already_had_tables
    (SQLite): the DB already had tables and NO alembic_version row, so
    repair() must heal it but must NOT create a version row — stamping
    it would hide unapplied migrations (the v0.4 stamp bug).
    """
    engine = create_engine(PG_URL)
    before = _version(engine)
    assert before is not None, "PG test DB should be at head before this test"
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS usage_counters"))
            conn.execute(
                text("ALTER TABLE tenants DROP COLUMN IF EXISTS slug CASCADE")
            )
            conn.execute(text("DELETE FROM alembic_version"))
        assert "usage_counters" not in inspect(engine).get_table_names()
        assert "slug" not in {
            c["name"] for c in inspect(engine).get_columns("tenants")
        }
        assert _version(engine) is None

        monkeypatch.setenv("DATABASE_URL", PG_URL)
        from scripts.ensure_schema import repair

        repair()

        tables = set(inspect(engine).get_table_names())
        assert "usage_counters" in tables  # missing table healed
        assert "slug" in {  # missing column healed (+ backfilled)
            c["name"] for c in inspect(engine).get_columns("tenants")
        }
        # The rule: repair() must NOT stamp a database that already had
        # tables — there is still no alembic_version row at all.
        assert _version(engine) is None
    finally:
        _restore_version(engine, before)
        assert _version(engine) == before


@pg_only
def test_repair_leaves_existing_postgres_alembic_version_untouched(monkeypatch):
    """PG mirror of test_repair_leaves_existing_alembic_version_untouched.

    A drifted DB carrying an OLD version row must keep that row:
    repair() heals schema, it never rewrites migration state.
    """
    engine = create_engine(PG_URL)
    before = _version(engine)
    assert before is not None, "PG test DB should be at head before this test"
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE alembic_version SET version_num = :rev"),
                {"rev": "0001_secure_foundation"},
            )
        assert _version(engine) == "0001_secure_foundation"

        monkeypatch.setenv("DATABASE_URL", PG_URL)
        from scripts.ensure_schema import repair

        repair()

        assert _version(engine) == "0001_secure_foundation"
    finally:
        _restore_version(engine, before)
        assert _version(engine) == before
