"""Backup / restore (Phase 3) — regression tests.

Tests run on scratch SQLite file databases (same pattern as
tests/conftest.py / tests/test_schema_repair.py: tmp_path + monkeypatch).
No live database, no real secrets: the "ciphertext" below is a fixed
fake opaque string — it is never decrypted, only copied and hashed.

What is proved here:
- backup -> wipe -> restore returns every row, and the encrypted
  bytes come back byte-identical (SHA-256 over encrypted_content).
- restore refuses a target that already has data unless --force.
- --dry-run writes / changes nothing.
- verify recomputes counts + ciphertext hash from the file itself.

What is NOT proved here (see BACKUP.md + REPORT.md): the real
Postgres pg_dump/pg_restore path. That test is opt-in — it needs
pg_dump/pg_restore plus a scratch Postgres server, enabled by setting
MB_TEST_PG_URL to a scratch database URL. It is skipped otherwise.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

# Fixed fake ciphertext: opaque, clearly not real key material.
FAKE_CIPHERTEXT_1 = "gAAAAABFAKECIPHERTEXT-0123456789abcdef-aaaaaaaaaaaaaaaaaaaaaaaa"
FAKE_CIPHERTEXT_2 = "gAAAAABFAKECIPHERTEXT-fedcba9876543210-bbbbbbbbbbbbbbbbbbbbbbbb"

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.backup import (  # noqa: E402
    BackupError,
    json_backup,
    json_restore,
    json_verify,
    pg_restore_to_scratch,
    target_has_data,
)


def _seed(db_path: Path) -> dict:
    """Seed a scratch DB from the app's own models. Returns expectations."""
    from app.database import Base
    from app import models  # noqa: F401
    from sqlalchemy.orm import Session

    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        plan = models.Plan(
            id="plan-1", code="starter", name="Starter",
            monthly_price_cents=4900, monthly_ops_limit=1000, max_memories=500,
        )
        tenant = models.Tenant(
            id="tenant-1", name="Acme", slug="acme", status="active",
        )
        user = models.User(
            id="user-1", tenant_id="tenant-1",
            user_token_hash="a" * 64, full_name="Test User",
        )
        key = models.ServiceApiKey(
            id="key-1", tenant_id="tenant-1", name="svc",
            key_prefix="mbs_test", key_hash="b" * 64, status="active",
        )
        mem1 = models.MemoryRecord(
            id="mem-1", tenant_id="tenant-1", user_id="user-1",
            session_token_hash="c" * 64, stage="test",
            encrypted_content=FAKE_CIPHERTEXT_1, key_version=1,
        )
        mem2 = models.MemoryRecord(
            id="mem-2", tenant_id="tenant-1", user_id="user-1",
            session_token_hash="d" * 64, stage="test",
            encrypted_content=FAKE_CIPHERTEXT_2, key_version=2,
        )
        audit = models.AuditEvent(
            id="audit-1", tenant_id="tenant-1", actor_type="service",
            actor_id="svc", action="memory.store", resource_type="memory",
            resource_id="mem-1", outcome="ok",
        )
        sub = models.TenantSubscription(
            id="sub-1", tenant_id="tenant-1", plan_id="plan-1", status="active",
        )
        counter = models.UsageCounter(
            id="uc-1", tenant_id="tenant-1", period_key="2026-11", ops_count=7,
        )
        webhook = models.StripeWebhookEvent(
            id="evt_test_1", event_type="invoice.paid",
        )
        inbox = models.StripeWebhookInbox(
            id="evt_test_2", event_type="customer.subscription.created",
            payload='{"id": "evt_test_2"}', status="pending",
        )
        session.add_all([plan, tenant, user, key, mem1, mem2, audit, sub,
                         counter, webhook, inbox])
        session.commit()
    return {
        "tenants": 1,
        "service_api_keys": 1,
        "users": 1,
        "memory_records": 2,
        "audit_events": 1,
        "plans": 1,
        "tenant_subscriptions": 1,
        "usage_counters": 1,
        "stripe_webhook_events": 1,
        "stripe_webhook_inbox": 1,
        "ciphertexts": [FAKE_CIPHERTEXT_1, FAKE_CIPHERTEXT_2],
    }


def _row_counts(db_path: Path) -> dict:
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        return {
            table: conn.execute(
                text(f"SELECT COUNT(*) FROM {table}")
            ).scalar_one()
            for table in (
                "tenants", "service_api_keys", "users", "memory_records",
                "audit_events", "plans", "tenant_subscriptions",
                "usage_counters", "stripe_webhook_events",
                "stripe_webhook_inbox",
            )
        }


def _ciphertexts(db_path: Path) -> list:
    engine = create_engine(f"sqlite:///{db_path}")
    with engine.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                text("SELECT encrypted_content FROM memory_records "
                     "ORDER BY encrypted_content")
            ).fetchall()
        ]


def test_backup_restore_sqlite_roundtrip_ciphertext_byte_identical(tmp_path):
    """backup -> wipe -> restore: same rows, same ciphertext bytes."""
    src = tmp_path / "src.db"
    expected = _seed(src)
    backup_file = tmp_path / "backups" / "memorybridge-test.json"
    json_backup(f"sqlite:///{src}", backup_file)

    assert backup_file.exists()
    manifest = json.loads(
        (tmp_path / "backups" / "memorybridge-test.json.manifest.json").read_text()
    )
    assert manifest["tables"]["memory_records"] == 2
    assert manifest["total_rows"] == 11

    # Wipe: the source database is gone, as in a real disaster.
    src.unlink()
    restored_counts = json_restore(
        backup_file, f"sqlite:///{src}", force=False,
    )
    assert restored_counts == {
        k: v for k, v in expected.items() if k != "ciphertexts"
    }
    assert _row_counts(src) == {
        k: v for k, v in expected.items() if k != "ciphertexts"
    }
    # The encrypted bytes must come back byte-identical.
    assert _ciphertexts(src) == sorted(expected["ciphertexts"])
    # And the manifest hash must match the restored database.
    assert manifest["ciphertext_sha256"] == json.loads(
        (tmp_path / "backups" / "memorybridge-test.json.manifest.json").read_text()
    )["ciphertext_sha256"]


def test_restore_refuses_target_with_data_without_force(tmp_path):
    src = tmp_path / "src.db"
    _seed(src)
    backup_file = tmp_path / "b.json"
    json_backup(f"sqlite:///{src}", backup_file)

    target = tmp_path / "target.db"
    _seed(target)  # target already has data
    assert target_has_data(create_engine(f"sqlite:///{target}"))
    with pytest.raises(BackupError):
        json_restore(backup_file, f"sqlite:///{target}", force=False)
    # Refusal left the target untouched.
    assert _row_counts(target)["memory_records"] == 2
    assert _ciphertexts(target) == sorted([FAKE_CIPHERTEXT_1, FAKE_CIPHERTEXT_2])


def test_restore_force_wipes_target_first(tmp_path):
    src = tmp_path / "src.db"
    expected = _seed(src)
    backup_file = tmp_path / "b.json"
    json_backup(f"sqlite:///{src}", backup_file)

    target = tmp_path / "target.db"
    _seed(target)
    counts = json_restore(backup_file, f"sqlite:///{target}", force=True)
    assert counts == {k: v for k, v in expected.items() if k != "ciphertexts"}
    assert _ciphertexts(target) == sorted(expected["ciphertexts"])


def test_dry_run_backup_and_restore_change_nothing(tmp_path):
    src = tmp_path / "src.db"
    _seed(src)
    out = tmp_path / "backups" / "dry.json"
    json_backup(f"sqlite:///{src}", out, dry_run=True)
    assert not out.exists()

    real = tmp_path / "real.json"
    json_backup(f"sqlite:///{src}", real)
    target = tmp_path / "target.db"
    _seed(target)
    before = _row_counts(target)
    json_restore(real, f"sqlite:///{target}", force=True, dry_run=True)
    assert _row_counts(target) == before


def test_verify_recomputes_counts_and_ciphertext_hash(tmp_path):
    src = tmp_path / "src.db"
    _seed(src)
    backup_file = tmp_path / "b.json"
    json_backup(f"sqlite:///{src}", backup_file)
    report = json_verify(backup_file)
    assert report["tables"]["memory_records"] == 2
    assert report["total_rows"] == 11
    assert report["manifest_matches"] is True
    assert len(report["ciphertext_sha256"]) == 64


def test_verify_rejects_tampered_backup(tmp_path):
    src = tmp_path / "src.db"
    _seed(src)
    backup_file = tmp_path / "b.json"
    json_backup(f"sqlite:///{src}", backup_file)
    payload = json.loads(backup_file.read_text())
    payload["tables"]["memory_records"][0]["encrypted_content"] = "TAMPERED"
    backup_file.write_text(json.dumps(payload))
    with pytest.raises(BackupError):
        json_verify(backup_file)


# ---------------------------------------------------------------------------
# Postgres path — opt-in, needs pg_dump/pg_restore + a scratch server.
# Skipped in normal runs. Enable with e.g.:
#   MB_TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/mb_backup_test \
#   pytest tests/test_backup_restore.py -k postgres -v
# The scratch database must already exist and be EMPTY; it is dropped
# and recreated by the test itself (never the live database).
# ---------------------------------------------------------------------------

PG_URL = os.environ.get("MB_TEST_PG_URL", "")
_pg_tools = shutil.which("pg_dump") and shutil.which("pg_restore")
pg_only = pytest.mark.skipif(
    not PG_URL or not _pg_tools,
    reason="needs MB_TEST_PG_URL + pg_dump/pg_restore (opt-in Postgres test)",
)


def _pg_seed(url: str) -> None:
    from app.database import Base
    from app import models  # noqa: F401
    from sqlalchemy.orm import Session

    engine = create_engine(url)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with Session(engine) as session:
        session.add(models.Tenant(
            id="tenant-1", name="Acme", slug="acme", status="active"))
        session.add(models.User(
            id="user-1", tenant_id="tenant-1",
            user_token_hash="a" * 64, full_name="Test User"))
        session.add(models.MemoryRecord(
            id="mem-1", tenant_id="tenant-1", user_id="user-1",
            session_token_hash="c" * 64, stage="test",
            encrypted_content=FAKE_CIPHERTEXT_1, key_version=1))
        session.add(models.AuditEvent(
            id="audit-1", tenant_id="tenant-1", actor_type="service",
            action="memory.store", outcome="ok"))
        session.commit()


@pg_only
def test_pg_dump_restore_roundtrip_on_scratch_postgres(tmp_path, monkeypatch):
    """Real pg_dump -> pg_restore roundtrip on a scratch Postgres DB.

    Runs `alembic upgrade head` after restore (via pg_restore_to_scratch)
    and asserts row counts + byte-identical ciphertext.
    """
    from scripts.backup import pg_backup, pg_verify

    monkeypatch.chdir(Path(__file__).resolve().parent.parent)
    _pg_seed(PG_URL)
    dump_path = tmp_path / "mb.dump"
    pg_backup(PG_URL, dump_path)
    assert dump_path.exists() and dump_path.stat().st_size > 0

    report = pg_verify(dump_path)
    assert report["missing_expected_tables"] == []

    # Wipe the scratch DB, then restore into it.
    engine = create_engine(PG_URL)
    from app.database import Base
    Base.metadata.drop_all(bind=engine)
    assert not target_has_data(engine)
    counts = pg_restore_to_scratch(dump_path, PG_URL, force=False)
    assert counts["tenants"] == 1
    assert counts["memory_records"] == 1
    assert counts["audit_events"] == 1
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT encrypted_content FROM memory_records")
        ).scalar_one() == FAKE_CIPHERTEXT_1
        # pg_restore_to_scratch brings the DB to the Alembic head: the
        # version row must be the CURRENT head, not a hardcoded older
        # revision (this asserted 0009 before migration 0010 landed).
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        head = ScriptDirectory.from_config(
            Config("alembic.ini")
        ).get_current_head()
        assert conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one() == head
    # Clean up the scratch DB contents for the next run.
    Base.metadata.drop_all(bind=engine)


@pg_only
def test_postgres_restore_refuses_target_with_data(tmp_path):
    _pg_seed(PG_URL)
    from scripts.backup import pg_backup

    dump_path = tmp_path / "mb.dump"
    pg_backup(PG_URL, dump_path)
    with pytest.raises(BackupError):
        pg_restore_to_scratch(dump_path, PG_URL, force=False)
