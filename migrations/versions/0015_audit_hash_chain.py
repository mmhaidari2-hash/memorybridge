"""Audit hash chain: prev_hash + event_hash on audit_events.

Each chained audit row carries the SHA-256 of its canonical field
string (see app/audit.py) and the hash of the previous chained row in
the same scope (tenant_id, or "__system__" for NULL-tenant rows), so
tampering with, deleting, or reordering a chained row is detectable
by ``verify_audit_chain``. Both columns are nullable: pre-0015 rows
keep NULL hashes, are never retro-chained, and verification reports
them as an unverified legacy prefix. No data migration, no indexes
(chain verification orders by the existing tenant/created index).

Revision ID: 0015_audit_hash_chain
Revises: 0014_subscription_memory_counter
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa

revision = "0015_audit_hash_chain"
down_revision = "0014_subscription_memory_counter"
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
        "audit_events",
        sa.Column("prev_hash", sa.String(64), nullable=True),
    )
    _add_column_if_missing(
        "audit_events",
        sa.Column("event_hash", sa.String(64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("audit_events", "event_hash")
    op.drop_column("audit_events", "prev_hash")
