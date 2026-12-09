"""Regression: migration 0013 must survive repair()-healed columns.

ensure_schema.repair() adds attempts/last_error/updated_at at app
startup, so a live DB can hold the columns while alembic_version still
says 0012. The migration must add only what is missing instead of
failing with DuplicateColumn (found 8 Dec 2026 by strong-verify
against the restored live backup).
"""

from __future__ import annotations

import pathlib

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _alembic_config(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


def test_0013_upgrade_tolerates_pre_healed_columns(monkeypatch, tmp_path):
    url = f"sqlite:///{tmp_path}/mig.db"
    monkeypatch.setenv("DATABASE_URL", url)
    from app.config import clear_settings_cache

    clear_settings_cache()
    cfg = _alembic_config(url)
    command.upgrade(cfg, "0012_provable_memory_receipts")
    engine = create_engine(url)
    with engine.begin() as conn:
        # Simulate repair() healing the columns before the migration ran.
        conn.execute(
            text(
                "ALTER TABLE stripe_webhook_inbox "
                "ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        )
        conn.execute(
            text("ALTER TABLE stripe_webhook_inbox ADD COLUMN last_error TEXT")
        )
        conn.execute(
            text("ALTER TABLE stripe_webhook_inbox ADD COLUMN updated_at DATETIME")
        )
    command.upgrade(cfg, "0013_webhook_inbox_retry")
    cols = {c["name"] for c in inspect(engine).get_columns("stripe_webhook_inbox")}
    assert {"attempts", "last_error", "updated_at"} <= cols
    with engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    assert version == "0013_webhook_inbox_retry"
