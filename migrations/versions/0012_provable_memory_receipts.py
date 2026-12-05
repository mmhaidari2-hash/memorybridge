"""Provable-memory receipts: five nullable columns on memory_records.

The receipt is 1:1 with a memory record and shares its lifecycle, so it
lives as columns on the row (same commit on store/update, dies with the
row on delete). All nullable: pre-feature rows keep NULL, and NULL is the
honest "no receipt" marker. No data migration, no new indexes.

Revision ID: 0012_provable_memory_receipts
Revises: 0011_key_recovery
Create Date: 2026-12-04
"""

from alembic import op
import sqlalchemy as sa

revision = "0012_provable_memory_receipts"
down_revision = "0011_key_recovery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "memory_records",
        sa.Column("receipt_content_sha256", sa.String(64), nullable=True),
    )
    op.add_column(
        "memory_records",
        sa.Column("receipt_signature", sa.String(64), nullable=True),
    )
    op.add_column(
        "memory_records",
        sa.Column("receipt_key_id", sa.String(32), nullable=True),
    )
    op.add_column(
        "memory_records",
        sa.Column("receipt_algorithm", sa.String(32), nullable=True),
    )
    op.add_column(
        "memory_records",
        sa.Column("receipt_issued_at", sa.DateTime, nullable=True),
    )


def downgrade() -> None:
    op.drop_column("memory_records", "receipt_issued_at")
    op.drop_column("memory_records", "receipt_algorithm")
    op.drop_column("memory_records", "receipt_key_id")
    op.drop_column("memory_records", "receipt_signature")
    op.drop_column("memory_records", "receipt_content_sha256")
