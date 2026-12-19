"""Archive sessions/turns/photos for public session cards."""
import sqlalchemy as sa
from alembic import op
revision = "0016_archive_sessions"
down_revision = "0015_internal_tenant"
branch_labels = None
depends_on = None

def upgrade() -> None:
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "archive_sessions" not in tables:
        op.create_table("archive_sessions",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("tenant_id", sa.String(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("title", sa.String(200), nullable=False, server_default="Archived conversation"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("closed_at", sa.DateTime(), nullable=True))
        op.create_index("ix_archive_sessions_tenant_id", "archive_sessions", ["tenant_id"])
    if "archive_turns" not in tables:
        op.create_table("archive_turns",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("session_id", sa.String(), sa.ForeignKey("archive_sessions.id"), nullable=False),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("role", sa.String(20), nullable=False),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False))
        op.create_index("ix_archive_turns_session_id", "archive_turns", ["session_id"])
    if "archive_photos" not in tables:
        op.create_table("archive_photos",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("session_id", sa.String(), sa.ForeignKey("archive_sessions.id"), nullable=False),
            sa.Column("filename", sa.String(200), nullable=False),
            sa.Column("content_type", sa.String(100), nullable=False, server_default="image/jpeg"),
            sa.Column("data_b64", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False))
        op.create_index("ix_archive_photos_session_id", "archive_photos", ["session_id"])

def downgrade() -> None:
    op.drop_table("archive_photos"); op.drop_table("archive_turns"); op.drop_table("archive_sessions")
