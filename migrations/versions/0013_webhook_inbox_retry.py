"""Webhook inbox retry bookkeeping for the recovery sweeper.

Adds ``attempts`` / ``last_error`` / ``updated_at`` to
``stripe_webhook_inbox`` so the background sweeper can re-run stuck
pending/failed rows with exponential backoff and a bounded attempt
count instead of leaving a failed webhook stranded forever.

Revision ID: 0013_webhook_inbox_retry
Revises: 0012_provable_memory_receipts
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa

revision = "0013_webhook_inbox_retry"
down_revision = "0012_provable_memory_receipts"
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
        "stripe_webhook_inbox",
        sa.Column(
            "attempts",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    _add_column_if_missing(
        "stripe_webhook_inbox",
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    _add_column_if_missing(
        "stripe_webhook_inbox",
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )
    # Backfill: pre-0013 rows were last touched when they were created,
    # so the sweeper's backoff clock starts from created_at for them.
    op.execute(
        "UPDATE stripe_webhook_inbox SET updated_at = created_at "
        "WHERE updated_at IS NULL"
    )


def downgrade() -> None:
    op.drop_column("stripe_webhook_inbox", "updated_at")
    op.drop_column("stripe_webhook_inbox", "last_error")
    op.drop_column("stripe_webhook_inbox", "attempts")
