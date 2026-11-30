"""Add key_hash_version to service_api_keys (peppered v2 API keys).

Revision ID: 0009_api_key_hash_version
Revises: 0008_stripe_webhook_inbox
Create Date: 2026-11-30
"""

from alembic import op
import sqlalchemy as sa

revision = "0009_api_key_hash_version"
down_revision = "0008_stripe_webhook_inbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing rows are v1 hashes (plain SHA-256), so the default is 1.
    op.add_column(
        "service_api_keys",
        sa.Column("key_hash_version", sa.Integer(), nullable=False, server_default="1"),
    )


def downgrade() -> None:
    op.drop_column("service_api_keys", "key_hash_version")
