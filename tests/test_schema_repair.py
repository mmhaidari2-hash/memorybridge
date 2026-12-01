"""repair() heals missing tables/columns and stamps alembic_version ONLY
for a database it built from empty.

Regression tests for the v0.4 stamp bug: the old repair() stamped
Alembic at head (0008) on EVERY database without running any migration,
so a drifted database looked fully migrated while migration effects
(notably the 0004 audit FK change) might never have been applied.
The new contract (scripts/ensure_schema.py): stamp only when no tables
existed before repair — then the schema was just built from the current
models, which equal the head schema, so the stamp is truthful.
"""

import sqlite3

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text


def _head_revision() -> str:
    """Current Alembic head: repair() must stamp exactly this."""
    cfg = Config("alembic.ini")
    return ScriptDirectory.from_config(cfg).get_current_head()


def _repair_on_db(db_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    from scripts.ensure_schema import repair

    repair()
    return db_path


def _tables(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def test_repair_stamps_only_a_database_it_built_from_empty(tmp_path, monkeypatch):
    # Fresh database: repair() builds it from the current models, which
    # equal the head migration schema, so stamping head is truthful —
    # and a later `alembic upgrade head` is then a no-op, not an error.
    db_path = _repair_on_db(tmp_path / "fresh.db", monkeypatch)
    tables = _tables(db_path)
    assert "tenants" in tables
    assert "audit_events" in tables
    assert "memory_records" in tables
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    finally:
        conn.close()
    assert version == _head_revision()


def test_repair_never_stamps_a_database_that_already_had_tables(tmp_path, monkeypatch):
    # Any pre-existing table means the database may be drifted: stamping
    # it would hide unapplied migrations (the v0.4 stamp bug). repair()
    # must heal it but leave alembic_version alone — here there is not
    # even a version row, and repair() must not create one.
    db_path = tmp_path / "partial.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE tenants (id VARCHAR NOT NULL PRIMARY KEY)"))
    _repair_on_db(db_path, monkeypatch)
    assert "alembic_version" not in _tables(db_path)


def test_repair_leaves_existing_alembic_version_untouched(tmp_path, monkeypatch):
    db_path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE alembic_version "
                "(version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
        )
        conn.execute(
            text("INSERT INTO alembic_version VALUES ('0001_secure_foundation')")
        )
    _repair_on_db(db_path, monkeypatch)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone()[0] == (
            "0001_secure_foundation"
        )
    finally:
        conn.close()


def test_repair_heals_legacy_tenants_table_on_sqlite(tmp_path, monkeypatch):
    # Legacy tenants table without slug / deleted_at (pre-0002 shape).
    # The old repair() raised here: its slug backfill used Postgres-only
    # SQL (id::text / btrim) and ALTER COLUMN ... SET NOT NULL.
    db_path = tmp_path / "legacy.db"
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE tenants ("
                "id VARCHAR NOT NULL PRIMARY KEY, name VARCHAR(200), "
                "status VARCHAR(32), created_at DATETIME)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO tenants (id, name, status, created_at) VALUES "
                "('00000000-0000-4000-8000-000000000001', 'Default Tenant', "
                "'active', CURRENT_TIMESTAMP)"
            )
        )
    _repair_on_db(db_path, monkeypatch)  # must not raise on SQLite
    cols = {
        c["name"]
        for c in inspect(create_engine(f"sqlite:///{db_path}")).get_columns("tenants")
    }
    assert "slug" in cols
    assert "deleted_at" in cols
    conn = sqlite3.connect(db_path)
    try:
        slug = conn.execute("SELECT slug FROM tenants").fetchone()[0]
        assert slug  # backfilled, not NULL/empty
        assert "alembic_version" not in _tables(db_path)
    finally:
        conn.close()
