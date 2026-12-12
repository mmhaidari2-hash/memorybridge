"""Bring drifted Railway/Postgres schemas up to the current models.

Contract (v0.4 consolidation, 2026-11-28):
- repair() heals what it can prove: it creates missing tables
  (``Base.metadata.create_all``) and adds a hardcoded list of missing
  columns with backfills.
- ``alembic_version`` is stamped ONLY when repair() itself built the
  database from empty (no tables existed before repair). In that case
  the schema was just built from the current models, which equal the
  head migration schema, so stamping head is truthful.
- repair() NEVER stamps a database that already had tables. That was
  the v0.4 stamp bug: the old code stamped Alembic at head (0008)
  without running any migration, which made a drifted database *look*
  fully migrated while migration effects (notably the 0004 audit FK
  change from CASCADE to RESTRICT) might never have been applied.
- Migration state otherwise belongs to Alembic only: run
  ``alembic upgrade head`` (docker-compose does this before uvicorn;
  on Railway it must be run as a one-off command) so pending
  migrations actually execute. If a healed database has tables but no
  (or an old) alembic_version, verify the schema and stamp/upgrade
  manually — repair() will not guess.
"""

from __future__ import annotations

import logging
import sys

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

from app.database import Base, get_database_url
from app import models  # noqa: F401 — register mappers

logger = logging.getLogger("memorybridge.schema_repair")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

DEFAULT_TENANT_ID = "00000000-0000-4000-8000-000000000001"


def _cols(insp, table: str) -> set[str]:
    if table not in insp.get_table_names():
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _head_revision() -> str:
    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    return script.get_current_head()


def _stamp(conn, revision: str) -> None:
    """Write alembic_version. Call ONLY for a database repair() built from empty."""
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS alembic_version ("
            "version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
        )
    )
    row = conn.execute(text("SELECT version_num FROM alembic_version")).fetchone()
    if row:
        conn.execute(
            text("UPDATE alembic_version SET version_num = :rev"),
            {"rev": revision},
        )
    else:
        conn.execute(
            text("INSERT INTO alembic_version (version_num) VALUES (:rev)"),
            {"rev": revision},
        )
    logger.warning("stamped alembic_version=%s", revision)


def _ensure_default_tenant(conn) -> None:
    insp = inspect(conn)
    if "tenants" not in insp.get_table_names():
        return
    row = conn.execute(
        text("SELECT id FROM tenants WHERE id = :id"),
        {"id": DEFAULT_TENANT_ID},
    ).fetchone()
    if row:
        return
    conn.execute(
        text(
            "INSERT INTO tenants (id, name, slug, status, created_at) "
            "VALUES (:id, 'Default Tenant', 'default', 'active', CURRENT_TIMESTAMP)"
        ),
        {"id": DEFAULT_TENANT_ID},
    )


def _add_col(conn, table: str, ddl: str) -> None:
    logger.warning("repairing %s.%s", table, ddl.split()[0])
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {ddl}"))


def _set_not_null(conn, table: str, column: str, is_pg: bool) -> None:
    """Enforce NOT NULL after a backfill.

    ``ALTER COLUMN ... SET NOT NULL`` is Postgres-only; SQLite cannot do
    it without a table rebuild, which repair() must never attempt
    implicitly. On non-Postgres dialects the column stays nullable and
    the operator is warned to run ``alembic upgrade head`` instead.
    """
    if not is_pg:
        logger.warning(
            "skipping SET NOT NULL on %s.%s (non-Postgres dialect); "
            "run `alembic upgrade head` to enforce it",
            table,
            column,
        )
        return
    conn.execute(
        text(f"ALTER TABLE {table} ALTER COLUMN {column} SET NOT NULL")
    )


def _repair_table_columns(conn) -> None:
    # Postgres-only SQL (``::`` casts, ``ALTER COLUMN ... SET NOT NULL``)
    # used to make this function raise on SQLite drifted databases.
    # The statements below are written portably (CAST / trim) and the
    # SET NOT NULL steps are Postgres-only, so repair() also completes
    # on SQLite instead of aborting before create_all runs.
    is_pg = conn.dialect.name == "postgresql"
    insp = inspect(conn)
    tables = set(insp.get_table_names())

    if "tenants" in tables:
        cols = _cols(insp, "tenants")
        if "slug" not in cols:
            _add_col(conn, "tenants", "slug VARCHAR(100)")
            conn.execute(
                text(
                    "UPDATE tenants SET slug = 'tenant-' || substr(replace(CAST(id AS TEXT), '-', ''), 1, 8) "
                    "WHERE slug IS NULL OR trim(slug) = ''"
                )
            )
            conn.execute(
                text("UPDATE tenants SET slug = 'default' WHERE id = :id"),
                {"id": DEFAULT_TENANT_ID},
            )
            _set_not_null(conn, "tenants", "slug", is_pg)
            conn.execute(
                text("CREATE UNIQUE INDEX IF NOT EXISTS ix_tenants_slug ON tenants (slug)")
            )
        insp = inspect(conn)
        cols = _cols(insp, "tenants")
        if "status" not in cols:
            _add_col(conn, "tenants", "status VARCHAR(32) NOT NULL DEFAULT 'active'")
        if "is_internal" not in cols:
            _add_col(conn, "tenants", "is_internal BOOLEAN NOT NULL DEFAULT FALSE")
        if "name" not in cols:
            _add_col(conn, "tenants", "name VARCHAR(200) NOT NULL DEFAULT 'Tenant'")
        if "created_at" not in cols:
            _add_col(
                conn,
                "tenants",
                "created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP",
            )
        if "deleted_at" not in cols:
            _add_col(conn, "tenants", "deleted_at TIMESTAMP NULL")

    _ensure_default_tenant(conn)
    insp = inspect(conn)

    if "users" in tables:
        cols = _cols(insp, "users")
        if "tenant_id" not in cols:
            _add_col(conn, "users", "tenant_id VARCHAR")
            conn.execute(
                text("UPDATE users SET tenant_id = :tid WHERE tenant_id IS NULL"),
                {"tid": DEFAULT_TENANT_ID},
            )
            _set_not_null(conn, "users", "tenant_id", is_pg)
            conn.execute(
                text("CREATE INDEX IF NOT EXISTS ix_users_tenant_id ON users (tenant_id)")
            )

    if "memory_records" in tables:
        cols = _cols(insp, "memory_records")
        if "tenant_id" not in cols:
            _add_col(conn, "memory_records", "tenant_id VARCHAR")
            conn.execute(
                text(
                    "UPDATE memory_records SET tenant_id = :tid WHERE tenant_id IS NULL"
                ),
                {"tid": DEFAULT_TENANT_ID},
            )
            _set_not_null(conn, "memory_records", "tenant_id", is_pg)
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_memory_records_tenant_id "
                    "ON memory_records (tenant_id)"
                )
            )
        if "key_version" not in cols:
            _add_col(
                conn,
                "memory_records",
                "key_version INTEGER NOT NULL DEFAULT 1",
            )

    if "tenant_subscriptions" in tables:
        cols = _cols(insp, "tenant_subscriptions")
        if "last_stripe_event_ts" not in cols:
            _add_col(
                conn,
                "tenant_subscriptions",
                "last_stripe_event_ts INTEGER NOT NULL DEFAULT 0",
            )
        if "memories_count" not in cols:
            _add_col(
                conn,
                "tenant_subscriptions",
                "memories_count INTEGER NOT NULL DEFAULT 0",
            )
            # Backfill immediately (migration 0014's definition): the
            # DEFAULT 0 alone would leave a live database that already
            # holds memories with counter=0 — an under-count that
            # silently bypasses the memory quota until the next
            # `alembic upgrade head`. When memory_records does not
            # exist yet there is nothing to count (create_all below
            # builds it empty), so 0 is already truthful.
            if "memory_records" in tables:
                conn.execute(
                    text(
                        "UPDATE tenant_subscriptions SET memories_count = "
                        "(SELECT COUNT(*) FROM memory_records "
                        "WHERE memory_records.tenant_id = "
                        "tenant_subscriptions.tenant_id)"
                    )
                )

    if "service_api_keys" in tables:
        cols = _cols(insp, "service_api_keys")
        if "key_hash_version" not in cols:
            # Existing rows are v1 hashes (plain SHA-256), so backfill 1.
            _add_col(
                conn,
                "service_api_keys",
                "key_hash_version INTEGER NOT NULL DEFAULT 1",
            )

    if "stripe_webhook_inbox" in tables:
        cols = _cols(insp, "stripe_webhook_inbox")
        if "attempts" not in cols:
            # Retry bookkeeping for the recovery sweeper (migration 0013).
            _add_col(
                conn,
                "stripe_webhook_inbox",
                "attempts INTEGER NOT NULL DEFAULT 0",
            )
        if "last_error" not in cols:
            _add_col(conn, "stripe_webhook_inbox", "last_error TEXT NULL")
        if "updated_at" not in cols:
            _add_col(conn, "stripe_webhook_inbox", "updated_at TIMESTAMP NULL")
            conn.execute(
                text(
                    "UPDATE stripe_webhook_inbox SET updated_at = created_at "
                    "WHERE updated_at IS NULL"
                )
            )


def repair() -> None:
    url = get_database_url()
    engine = create_engine(url)

    with engine.begin() as conn:
        # Snapshot before healing: a database that already has tables may
        # be drifted, and stamping it would hide unapplied migrations.
        had_tables = bool(inspect(conn).get_table_names())
        _repair_table_columns(conn)

    logger.info("create_all_missing_tables")
    Base.metadata.create_all(bind=engine)

    if not had_tables:
        # Truthful stamp: this database was just built from the current
        # models (== head schema), so head is its real migration state.
        head = _head_revision()
        with engine.begin() as conn:
            _stamp(conn, head)
        logger.info("schema_repair_complete head=%s (built from empty)", head)
    else:
        # Deliberately NO stamp: pending migrations (e.g. the 0004 audit
        # FK change) must still run via `alembic upgrade head`.
        logger.warning(
            "schema_repair_complete: database already had tables, "
            "alembic_version left untouched; run `alembic upgrade head` "
            "to apply pending migrations"
        )


if __name__ == "__main__":
    try:
        repair()
    except Exception:
        logger.exception("schema_repair_failed")
        sys.exit(1)
