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


def upgrade() -> None:
    op.add_column(
        "memory_records",
        sa.Column("expires_at", sa.DateTime, nullable=True),
    )
    op.create_index(
        "ix_memory_records_expires_at", "memory_records", ["expires_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_memory_records_expires_at", table_name="memory_records")
    op.drop_column("memory_records", "expires_at")
