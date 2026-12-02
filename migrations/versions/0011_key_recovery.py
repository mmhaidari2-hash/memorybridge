"""Key recovery tables (B6, owner decision O-4 option (a)).

Recovery codes are one-time-use, HMAC-hashed (see ``app.recovery_codes``)
proofs of ownership issued at signup; a lost API key is re-issued only
after a recovery request is proved with a code and a 24-hour delay has
passed (the delay and cancellation live in ``key_recovery_requests``).

``recovery_codes``: one row per issued code. Only ``code_hash`` is stored
— the plaintext code is shown to the tenant once, at signup, and never
stored or logged. A code is spent by setting ``used_at``; superseded
codes (re-issued at re-issue time) are marked with ``superseded_at``.
``code_hash`` is unique so the same code can never be issued twice.

``key_recovery_requests``: one row per recovery attempt. ``status``
moves awaiting_code -> awaiting_delay -> completed | cancelled
(a locked request stays awaiting_code with ``locked_until`` set).
``failed_attempts`` counts wrong-code proofs; after
``MAX_FAILED_ATTEMPTS`` the request locks for ``LOCK_MINUTES``.

Revision ID: 0011_key_recovery
Revises: 0010_store_idempotency
Create Date: 2026-12-02
"""

from alembic import op
import sqlalchemy as sa

revision = "0011_key_recovery"
down_revision = "0010_store_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "recovery_codes",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String,
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "api_key_id",
            sa.String,
            sa.ForeignKey("service_api_keys.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True, index=True),
        sa.Column("used_at", sa.DateTime, nullable=True),
        sa.Column("superseded_at", sa.DateTime, nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )
    op.create_table(
        "key_recovery_requests",
        sa.Column("id", sa.String, primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String,
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column(
            "api_key_id",
            sa.String,
            sa.ForeignKey("service_api_keys.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("status", sa.String(32), nullable=False, server_default="awaiting_code"),
        sa.Column("failed_attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("locked_until", sa.DateTime, nullable=True),
        sa.Column("code_hash_used", sa.String(64), nullable=True),
        sa.Column("requested_at", sa.DateTime, nullable=False),
        sa.Column("available_at", sa.DateTime, nullable=True),
        sa.Column("completed_at", sa.DateTime, nullable=True),
        sa.Column("cancelled_at", sa.DateTime, nullable=True),
        sa.Column("created_at", sa.DateTime, nullable=False),
    )


def downgrade() -> None:
    op.drop_table("key_recovery_requests")
    op.drop_table("recovery_codes")
