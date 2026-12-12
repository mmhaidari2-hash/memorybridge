"""Internal (founder) tenant flag, key-claim table, dogfood seed.

Adds ``tenants.is_internal`` (seed-only flag: internal tenants bypass
plan quota/billing enforcement; encryption, receipts, audit and
isolation are unchanged), the ``founder_key_claims`` table backing
one-time key delivery, and seeds the internal dogfood tenant
``mahdi-doodombeh-dogfood`` with an active Free subscription and NO
API key (the key is issued later through a one-time claim).

Idempotent like 0013/0014: ``ensure_schema.repair()`` may heal the
column/table at app startup before this migration runs, and the seed
inserts only when the slug is absent.

Revision ID: 0015_internal_tenant
Revises: 0014_subscription_memory_counter
Create Date: 2026-12-09
"""

import uuid
from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa

revision = "0015_internal_tenant"
down_revision = "0014_subscription_memory_counter"
branch_labels = None
depends_on = None

FOUNDER_SLUG = "mahdi-doodombeh-dogfood"
FOUNDER_NAME = "Mahdi + Doodombeh (dogfood)"


def _existing_columns(table: str) -> set:
    inspector = sa.inspect(op.get_bind())
    return {c["name"] for c in inspector.get_columns(table)}


def _existing_tables() -> set:
    inspector = sa.inspect(op.get_bind())
    return set(inspector.get_table_names())


def _add_column_if_missing(table: str, column: sa.Column) -> None:
    if column.name not in _existing_columns(table):
        op.add_column(table, column)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def upgrade() -> None:
    _add_column_if_missing(
        "tenants",
        sa.Column(
            "is_internal",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )

    if "founder_key_claims" not in _existing_tables():
        op.create_table(
            "founder_key_claims",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column(
                "tenant_id",
                sa.String(),
                sa.ForeignKey("tenants.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("claim_token_hash", sa.String(64), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("claimed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index(
            "ix_founder_key_claims_tenant_id", "founder_key_claims", ["tenant_id"]
        )
        op.create_index(
            "ix_founder_key_claims_claim_token_hash",
            "founder_key_claims",
            ["claim_token_hash"],
            unique=True,
        )

    bind = op.get_bind()
    now = _now()

    # Ensure the Free plan row exists (the app seeds the catalog on
    # first use; on a fresh DB the migration may run before any app
    # startup, so seed the one row the founder subscription needs).
    plan_id = bind.execute(
        sa.text("SELECT id FROM plans WHERE code = 'free'")
    ).scalar()
    if plan_id is None:
        plan_id = str(uuid.uuid4())
        bind.execute(
            sa.text(
                "INSERT INTO plans (id, code, name, monthly_price_cents, "
                "currency, monthly_ops_limit, max_memories, "
                "stripe_price_id, is_public, created_at) VALUES "
                "(:id, 'free', 'Free', 0, 'usd', 1000, 100, NULL, 1, :now)"
            ),
            {"id": plan_id, "now": now},
        )

    tenant_id = bind.execute(
        sa.text("SELECT id FROM tenants WHERE slug = :slug"),
        {"slug": FOUNDER_SLUG},
    ).scalar()
    if tenant_id is None:
        tenant_id = str(uuid.uuid4())
        bind.execute(
            sa.text(
                "INSERT INTO tenants (id, name, slug, status, is_internal, "
                "created_at, deleted_at) VALUES "
                "(:id, :name, :slug, 'active', :is_internal, :now, NULL)"
            ),
            {
                "id": tenant_id,
                "name": FOUNDER_NAME,
                "slug": FOUNDER_SLUG,
                "is_internal": True,
                "now": now,
            },
        )
    else:
        # Slug already present (e.g. repair seeded it): make sure the
        # internal flag is set so the seed intent holds.
        bind.execute(
            sa.text("UPDATE tenants SET is_internal = :flag WHERE id = :id"),
            {"flag": True, "id": tenant_id},
        )

    sub_id = bind.execute(
        sa.text("SELECT id FROM tenant_subscriptions WHERE tenant_id = :tid"),
        {"tid": tenant_id},
    ).scalar()
    if sub_id is None:
        bind.execute(
            sa.text(
                "INSERT INTO tenant_subscriptions (id, tenant_id, plan_id, "
                "status, stripe_customer_id, stripe_subscription_id, "
                "current_period_start, current_period_end, "
                "last_stripe_event_ts, memories_count, created_at, "
                "updated_at) VALUES "
                "(:id, :tid, :pid, 'active', NULL, NULL, :now, NULL, 0, 0, "
                ":now, :now)"
            ),
            {"id": str(uuid.uuid4()), "tid": tenant_id, "pid": plan_id, "now": now},
        )


def downgrade() -> None:
    bind = op.get_bind()
    tenant_id = bind.execute(
        sa.text("SELECT id FROM tenants WHERE slug = :slug"),
        {"slug": FOUNDER_SLUG},
    ).scalar()
    if "founder_key_claims" in _existing_tables():
        op.drop_table("founder_key_claims")
    if tenant_id is not None:
        bind.execute(
            sa.text("DELETE FROM tenant_subscriptions WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
        bind.execute(
            sa.text("DELETE FROM tenants WHERE id = :tid"), {"tid": tenant_id}
        )
    if "is_internal" in _existing_columns("tenants"):
        op.drop_column("tenants", "is_internal")
