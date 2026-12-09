"""Memory TTL: expires_at on memory_records.

NULL means the memory never expires (every pre-0016 row). A store
with ``ttl_seconds`` sets ``expires_at = created_at + ttl``; expired
memories behave as not-found on every read path and are physically
removed by the background purge in routers/memory.py. The index
serves the purge's ``expires_at <= now`` scan.

Revision ID: 0016_memory_ttl
Revises: 0015_audit_hash_chain
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa

revision = "0016_memory_ttl"
down_revision = "0015_audit_hash_chain"
branch_labels = None
depends_on = None



def _existing_columns(table: str) -> set:
    inspector = sa.inspect(op.get_bind())
    return {c["name"] for c in inspector.get_columns(table)}


def _add_column_if_missing(table: str, column: sa.Column) -> None:
    # ensure_schema.repair() heals these columns at app startup, so on a
    # live DB they may already exist while alembic_version still points
    # at the previous revision. Adding unconditionally would fail with
    # DuplicateColumn and strand the migration.
    if column.name not in _existing_columns(table):
        op.add_column(table, column)

def upgrade() -> None:
    _add_column_if_missing(
        "memory_records",
        sa.Column("expires_at", sa.DateTime, nullable=True),
    )
    inspector = sa.inspect(op.get_bind())
    existing_indexes = {
        ix["name"] for ix in inspector.get_indexes("memory_records")
    }
    if "ix_memory_records_expires_at" not in existing_indexes:
        op.create_index(
            "ix_memory_records_expires_at", "memory_records", ["expires_at"]
        )


def downgrade() -> None:
    op.drop_index("ix_memory_records_expires_at", table_name="memory_records")
    op.drop_column("memory_records", "expires_at")
