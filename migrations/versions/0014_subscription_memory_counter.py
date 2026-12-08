"""O(1) memory counter on tenant_subscriptions.

Adds ``memories_count`` to ``tenant_subscriptions`` so the store quota
check and the billing snapshot read one counter column instead of
running ``COUNT(*)`` over ``memory_records`` on every store. The
counter is maintained transactionally by the store/delete paths
(increment on insert, floored decrement on delete) and backfilled
here with exactly the count the old quota check used: every
``memory_records`` row for the tenant (memory delete is a hard
delete, so no deleted-row filtering applies).

Revision ID: 0014_subscription_memory_counter
Revises: 0013_webhook_inbox_retry
Create Date: 2026-12-07
"""

from alembic import op
import sqlalchemy as sa

revision = "0014_subscription_memory_counter"
down_revision = "0013_webhook_inbox_retry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_subscriptions",
        sa.Column(
            "memories_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    # Backfill from the rows that already exist, mirroring the old
    # COUNT(*) quota definition exactly (all memory_records rows for
    # the tenant; deletes are hard deletes, so nothing is excluded).
    op.execute(
        "UPDATE tenant_subscriptions SET memories_count = "
        "(SELECT COUNT(*) FROM memory_records "
        "WHERE memory_records.tenant_id = tenant_subscriptions.tenant_id)"
    )


def downgrade() -> None:
    op.drop_column("tenant_subscriptions", "memories_count")
