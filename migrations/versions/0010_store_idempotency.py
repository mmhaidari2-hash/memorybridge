"""Add store idempotency columns to memory_records (Q7, hard test round 2).

Idempotent `POST /v1/memory/store` via an `Idempotency-Key` header:
`idempotency_key_hash` is the SHA-256 hex of the raw key (the raw key is
never stored) and `idempotency_fingerprint` is the SHA-256 of
stage + summary (plaintext is never stored). The unique constraint on
(tenant_id, user_id, idempotency_key_hash) scopes a key per tenant user
and collapses concurrent duplicate stores to one row. Columns are
nullable so pre-idempotency rows and key-less stores stay NULL (NULLs
are distinct under a unique constraint on both Postgres and SQLite).

The constraint is added via batch mode (as in 0002): plain
``op.create_unique_constraint`` has no SQLite support and would leave
a half-applied migration on SQLite.

Revision ID: 0010_store_idempotency
Revises: 0009_api_key_hash_version
Create Date: 2026-12-01
"""

from alembic import op
import sqlalchemy as sa

revision = "0010_store_idempotency"
down_revision = "0009_api_key_hash_version"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "memory_records",
        sa.Column("idempotency_key_hash", sa.String(64), nullable=True),
    )
    op.add_column(
        "memory_records",
        sa.Column("idempotency_fingerprint", sa.String(64), nullable=True),
    )
    with op.batch_alter_table("memory_records") as batch_op:
        batch_op.create_unique_constraint(
            "uq_memory_idempotency_key",
            ["tenant_id", "user_id", "idempotency_key_hash"],
        )


def downgrade() -> None:
    with op.batch_alter_table("memory_records") as batch_op:
        batch_op.drop_constraint("uq_memory_idempotency_key", type_="unique")
    op.drop_column("memory_records", "idempotency_fingerprint")
    op.drop_column("memory_records", "idempotency_key_hash")
