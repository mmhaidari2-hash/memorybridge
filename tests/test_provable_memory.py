"""Provable memory receipts (DESIGN.md §8) — cases 1-8, 10-13.

Written against the pinned design, not against any implementation:
every signature expectation is recomputed from the canonical string
(§1.3) with the fixed test signing key (``b"r" * 32``, set in
``tests/conftest.py``) — no hardcoded signature literal anywhere.

These tests are expected to FAIL against ``base/`` (which has no
receipt columns, no ``/v1/memory/verify`` endpoint and no signing
config) and to pass once the feature is implemented per DESIGN.md.
"""

import base64
import hashlib
import hmac
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, text
from sqlalchemy import create_engine

from alembic import command
from alembic.config import Config

from app import audit as audit_module
from app.config import clear_settings_cache
from app.models import AuditEvent, MemoryRecord, User
from app.security import decrypt_text, encrypt_text, hash_token
from tests.conftest import (
    ADMIN_HEADERS,
    PG_URL,
    SERVICE_HEADERS,
    USE_POSTGRES,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    engine,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

TEST_SIGNING_KEY = b"r" * 32
TEST_SIGNING_KEY_B64 = base64.b64encode(TEST_SIGNING_KEY).decode("ascii")
K1 = base64.b64encode(b"1" * 32).decode("ascii")
K2 = base64.b64encode(b"2" * 32).decode("ascii")

ISSUED_AT_FMT = "%Y-%m-%dT%H:%M:%S.%fZ"
RECEIPT_COLUMNS = (
    "receipt_content_sha256",
    "receipt_signature",
    "receipt_key_id",
    "receipt_algorithm",
    "receipt_issued_at",
)


# --- helpers ---------------------------------------------------------------


def _create_user_token(headers=SERVICE_HEADERS):
    resp = client.post(
        "/v1/auth/token", json={"full_name": "Provable User"}, headers=headers
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(summary, user_token, headers=SERVICE_HEADERS, stage="onboarding",
           session_token=None, idempotency_key=None):
    body = {"user_token": user_token, "summary": summary, "stage": stage}
    if session_token is not None:
        body["session_token"] = session_token
    extra = dict(headers)
    if idempotency_key is not None:
        extra["Idempotency-Key"] = idempotency_key
    return client.post("/v1/memory/store", json=body, headers=extra)


def _recall(user_token, session_token, headers=SERVICE_HEADERS):
    return client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )


def _verify(user_token, session_token, headers=SERVICE_HEADERS):
    return client.post(
        "/v1/memory/verify",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )


def _update(user_token, session_token, headers=SERVICE_HEADERS, **fields):
    body = {"user_token": user_token, "session_token": session_token}
    body.update(fields)
    return client.put("/v1/memory/update", json=body, headers=headers)


def _record():
    with TestingSessionLocal() as db:
        return db.query(MemoryRecord).one()


def _record_by_id(record_id):
    with TestingSessionLocal() as db:
        return db.query(MemoryRecord).filter(MemoryRecord.id == record_id).one()


def _parse_issued_at(value):
    return datetime.strptime(value, ISSUED_AT_FMT)


def _expected_signature(*, key, key_id, tenant_id, user_id, memory_id,
                        content_sha256, issued_at):
    """Recompute the HMAC from the canonical string (DESIGN.md §1.3)."""
    canonical = "\n".join([
        "mb-receipt:v1",
        key_id,
        tenant_id,
        user_id,
        memory_id,
        content_sha256,
        issued_at,
    ]).encode("utf-8")
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def _audit_count(action, outcome):
    audit_module.flush_audit(timeout=10)
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .count()
        )


def _assert_receipt_columns(columns):
    """Names, nullability and types of the five receipt columns (§3.2)."""
    assert set(columns) >= set(RECEIPT_COLUMNS)
    for name in RECEIPT_COLUMNS:
        assert columns[name]["nullable"] is True, name
    for name in (
        "receipt_content_sha256",
        "receipt_signature",
    ):
        assert "VARCHAR(64)" in str(columns[name]["type"]).upper(), name
    for name in (
        "receipt_key_id",
        "receipt_algorithm",
    ):
        assert "VARCHAR(32)" in str(columns[name]["type"]).upper(), name
    assert (
        "TIMESTAMP" in str(columns["receipt_issued_at"]["type"]).upper()
        or "DATETIME" in str(columns["receipt_issued_at"]["type"]).upper()
    )


# --- case 1: store issues a verifiable receipt ------------------------------


def test_store_issues_verifiable_receipt(api_client):
    summary = "Provable memory one"
    user_token = _create_user_token()

    resp = _store(summary, user_token)
    assert resp.status_code == 201, resp.text
    body = resp.json()
    receipt = body["receipt"]
    assert body["receipt_status"] == "present"
    assert receipt["algorithm"] == "hmac-sha256-v1"
    assert receipt["key_id"] == "receipt-v1"
    assert receipt["content_sha256"] == hashlib.sha256(summary.encode("utf-8")).hexdigest()
    assert len(receipt["content_sha256"]) == 64
    assert len(receipt["signature"]) == 64
    # issued_at parses as UTC ISO-8601 with Z (§1.3 rendering).
    _parse_issued_at(receipt["issued_at"])

    # Offline verification: recompute the HMAC from the canonical string
    # with the test key — no further API call.
    record = _record()
    assert _expected_signature(
        key=TEST_SIGNING_KEY,
        key_id=receipt["key_id"],
        tenant_id=record.tenant_id,
        user_id=record.user_id,
        memory_id=record.id,
        content_sha256=receipt["content_sha256"],
        issued_at=receipt["issued_at"],
    ) == receipt["signature"]

    # The DB row holds the same five values.
    assert record.receipt_content_sha256 == receipt["content_sha256"]
    assert record.receipt_signature == receipt["signature"]
    assert record.receipt_key_id == receipt["key_id"]
    assert record.receipt_algorithm == receipt["algorithm"]
    assert (
        record.receipt_issued_at.strftime(ISSUED_AT_FMT) == receipt["issued_at"]
    )


# --- case 2: recall carries the identical receipt ---------------------------


def test_recall_carries_identical_receipt(api_client):
    summary = "Provable memory two"
    user_token = _create_user_token()
    stored = _store(summary, user_token)
    assert stored.status_code == 201, stored.text
    stored_receipt = stored.json()["receipt"]
    session_token = stored.json()["session_token"]

    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["receipt"] == stored_receipt
    assert recalled.json()["receipt_status"] == "present"
    assert recalled.json()["summary"] == summary


# --- case 3: idempotent replay returns the original receipt ----------------


def test_idempotent_replay_returns_original_receipt(api_client):
    summary = "Provable memory three"
    user_token = _create_user_token()
    idem_key = "idem-prov-3-unique-key"

    first = _store(summary, user_token, idempotency_key=idem_key)
    assert first.status_code == 201, first.text
    second = _store(summary, user_token, idempotency_key=idem_key)
    assert second.status_code == 201, second.text

    assert second.json()["session_token"] == first.json()["session_token"]
    # A re-sign would change issued_at; the replay must return the
    # ORIGINAL receipt, byte-identical.
    assert second.json()["receipt"] == first.json()["receipt"]
    assert second.json()["receipt"]["signature"] == first.json()["receipt"]["signature"]
    assert second.json()["receipt"]["issued_at"] == first.json()["receipt"]["issued_at"]

    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1
    assert _audit_count("memory.store", "success") == 1
    assert _audit_count("memory.store", "duplicate") == 1


# --- case 4: update re-issues; stage-only does not --------------------------


def test_update_reissues_receipt_and_stage_only_does_not(api_client):
    user_token = _create_user_token()
    stored = _store("Original provable summary", user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]
    receipt_v1 = stored.json()["receipt"]
    record_id = _record().id

    updated = _update(
        user_token, session_token, summary="Updated provable summary"
    )
    assert updated.status_code == 200, updated.text
    receipt_v2 = updated.json()["receipt"]
    assert updated.json()["receipt_status"] == "present"
    assert _record().id == record_id  # same memory record
    assert receipt_v2["content_sha256"] == hashlib.sha256(
        "Updated provable summary".encode("utf-8")
    ).hexdigest()
    assert receipt_v2["content_sha256"] != receipt_v1["content_sha256"]
    assert receipt_v2["signature"] != receipt_v1["signature"]
    assert _parse_issued_at(receipt_v2["issued_at"]) > _parse_issued_at(
        receipt_v1["issued_at"]
    )

    verified = _verify(user_token, session_token)
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "valid"

    # Stage-only update leaves the receipt byte-identical.
    stage_only = _update(user_token, session_token, stage="archived")
    assert stage_only.status_code == 200, stage_only.text
    assert stage_only.json()["receipt"] == receipt_v2
    assert stage_only.json()["stage"] == "archived"

    verified_again = _verify(user_token, session_token)
    assert verified_again.status_code == 200, verified_again.text
    assert verified_again.json()["status"] == "valid"


# --- case 5: verify valid ----------------------------------------------------


def test_verify_valid(api_client):
    user_token = _create_user_token()
    stored = _store("Verify me, please", user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    resp = _verify(user_token, session_token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "valid"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is True
    assert body["memory_id"] == _record().id
    assert body["session_token"] == session_token
    assert _audit_count("memory.verify", "valid") == 1


# --- case 6: tamper -> verify fails (two sub-cases) --------------------------


def test_verify_tampered_content(api_client):
    summary = "Untampered original summary"
    user_token = _create_user_token()
    stored = _store(summary, user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]
    original_receipt = stored.json()["receipt"]

    # Tamper via the DB row (never by editing a response): re-encrypt a
    # DIFFERENT summary so decrypt still succeeds.
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).one()
        encrypted, _ = encrypt_text(
            "A completely different summary",
            tenant_id=record.tenant_id,
            user_id=record.user_id,
        )
        record.encrypted_content = encrypted
        db.commit()

    resp = _verify(user_token, session_token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is False
    # The canonical string is built from the STORED content hash, so the
    # stored signature still validates against the stored hash (§5.3).
    assert body["signature_valid"] is True
    assert _audit_count("memory.verify", "tampered") == 1

    # Verify never repairs the stored receipt.
    record = _record()
    assert record.receipt_signature == original_receipt["signature"]
    assert record.receipt_content_sha256 == original_receipt["content_sha256"]


def test_verify_tampered_signature(api_client):
    summary = "Signature tamper target"
    user_token = _create_user_token()
    stored = _store(summary, user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]
    original_signature = stored.json()["receipt"]["signature"]

    # Tamper via the DB row: flip one hex char of the stored signature.
    flipped_first = "0" if original_signature[0] != "0" else "1"
    flipped = flipped_first + original_signature[1:]
    assert flipped != original_signature
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).one()
        record.receipt_signature = flipped
        db.commit()

    resp = _verify(user_token, session_token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is False
    assert _audit_count("memory.verify", "tampered") == 1

    # Verify never repairs the stored receipt: the flipped value stays.
    assert _record().receipt_signature == flipped


# --- case 7: old (pre-feature) memory ---------------------------------------


def test_old_memory_recalls_fine(api_client):
    summary = "Pre-feature memory content"
    user_token = _create_user_token()
    session_token = "sess_old_memory_case7"
    with TestingSessionLocal() as db:
        user = db.query(User).one()
        encrypted, key_version = encrypt_text(
            summary, tenant_id=user.tenant_id, user_id=user.id
        )
        # Direct insert with all receipt columns NULL: a pre-feature row.
        record = MemoryRecord(
            tenant_id=user.tenant_id,
            user_id=user.id,
            session_token_hash=hash_token(session_token),
            stage="onboarding",
            encrypted_content=encrypted,
            key_version=key_version,
        )
        db.add(record)
        db.commit()
        record_id = record.id
        for column in RECEIPT_COLUMNS:
            assert getattr(record, column) is None

    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["receipt"] is None
    assert recalled.json()["receipt_status"] == "none"
    assert recalled.json()["summary"] == summary

    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=SERVICE_HEADERS
    )
    assert listed.status_code == 200, listed.text
    entries = [s for s in listed.json()["sessions"] if s["memory_id"] == record_id]
    assert len(entries) == 1
    assert entries[0]["has_receipt"] is False

    verified = _verify(user_token, session_token)
    assert verified.status_code == 200, verified.text
    body = verified.json()
    assert body["status"] == "no_receipt"
    assert body["content_hash_match"] is None
    assert body["signature_valid"] is None
    assert body["content_sha256"] is None
    assert body["key_id"] is None
    assert body["issued_at"] is None

    # Stage-only update stays receipt-less: no receipt is conjured.
    updated = _update(user_token, session_token, stage="archived")
    assert updated.status_code == 200, updated.text
    assert updated.json()["receipt"] is None
    assert updated.json()["receipt_status"] == "none"
    assert updated.json()["stage"] == "archived"
    assert all(
        getattr(_record_by_id(record_id), column) is None for column in RECEIPT_COLUMNS
    )


# --- case 8: missing key config fails closed ---------------------------------


def test_missing_key_config_fails_closed(monkeypatch, api_client):
    user_token = _create_user_token()
    stored = _store("Key-configured memory", user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]
    record_id = _record().id
    before = _record_by_id(record_id)
    before_content = before.encrypted_content
    before_stage = before.stage
    before_signature = before.receipt_signature

    # Remove BOTH signing-key vars, exactly as a deployment without the
    # feature configured would look.
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()

    # Store refused, no row written.
    refused = _store("Must not be stored", user_token)
    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"]["error"] == "receipt_signing_unavailable"
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1

    # Update with a new summary refused, row unchanged.
    refused_update = _update(
        user_token, session_token, summary="Must not overwrite"
    )
    assert refused_update.status_code == 503, refused_update.text
    assert refused_update.json()["detail"]["error"] == "receipt_signing_unavailable"
    after = _record_by_id(record_id)
    assert after.encrypted_content == before_content
    assert after.stage == before_stage
    assert after.receipt_signature == before_signature

    # Verify refused (checked before session resolution).
    refused_verify = _verify(user_token, session_token)
    assert refused_verify.status_code == 503, refused_verify.text
    assert refused_verify.json()["detail"]["error"] == "receipt_signing_unavailable"

    # Recall of an existing memory still works without the key.
    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["receipt_status"] == "present"
    assert recalled.json()["summary"] == "Key-configured memory"

    # Stage-only update still works without the key.
    stage_only = _update(user_token, session_token, stage="archived")
    assert stage_only.status_code == 200, stage_only.text
    assert stage_only.json()["stage"] == "archived"
    assert stage_only.json()["receipt"]["signature"] == before_signature

    assert _audit_count("memory.store", "receipt_signing_unavailable") == 1
    assert _audit_count("memory.update", "receipt_signing_unavailable") == 1
    assert _audit_count("memory.verify", "receipt_signing_unavailable") == 1


# --- case 10: rotation -------------------------------------------------------


def test_key_rotation(monkeypatch, api_client):
    def _apply_keys(keys_env, active_env):
        monkeypatch.setenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", keys_env)
        if active_env is None:
            monkeypatch.delenv(
                "MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False
            )
        else:
            monkeypatch.setenv(
                "MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", active_env
            )
        clear_settings_cache()

    user_token = _create_user_token()

    # Keys 1+2 present, active 1: store A under receipt-v1.
    _apply_keys(f"1:{K1},2:{K2}", "1")
    stored_a = _store("Rotation memory A", user_token)
    assert stored_a.status_code == 201, stored_a.text
    assert stored_a.json()["receipt"]["key_id"] == "receipt-v1"
    session_a = stored_a.json()["session_token"]

    # Switch active to 2: A still verifies (old key retained).
    _apply_keys(f"1:{K1},2:{K2}", "2")
    assert _verify(user_token, session_a).json()["status"] == "valid"

    # Store B under the new active key.
    stored_b = _store("Rotation memory B", user_token)
    assert stored_b.status_code == 201, stored_b.text
    assert stored_b.json()["receipt"]["key_id"] == "receipt-v2"
    session_b = stored_b.json()["session_token"]
    assert _verify(user_token, session_b).json()["status"] == "valid"

    # Drop version 1 from the keyring: A becomes key_unknown (hash still
    # computable, signature no longer checkable); B stays valid.
    _apply_keys(f"2:{K2}", "2")
    verify_a = _verify(user_token, session_a)
    assert verify_a.status_code == 200, verify_a.text
    assert verify_a.json()["status"] == "key_unknown"
    assert verify_a.json()["content_hash_match"] is True
    assert verify_a.json()["signature_valid"] is None
    assert verify_a.json()["key_id"] == "receipt-v1"
    assert _verify(user_token, session_b).json()["status"] == "valid"


# --- case 11: migration ------------------------------------------------------


def _alembic_config(sqlalchemy_url):
    """File-less Alembic config (same reason as conftest._alembic_config:
    a config file would fileConfig() away the app loggers)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url)
    return cfg


def _head_revision() -> str:
    """The migration chain's current head, read from the chain itself.

    No pinned revision (same pattern as test_pg_smoke): pinning the
    head re-breaks this file on every migration that lands above
    0012, while the receipt-column assertions below are what this
    test actually owns.
    """
    from alembic.script import ScriptDirectory

    return ScriptDirectory.from_config(_alembic_config("sqlite://")).get_current_head()


def test_migration_sqlite_round_trip(monkeypatch, tmp_path, api_client):
    """Scratch SQLite: upgrade to 0012 applies it, downgrade -1 drops
    the columns, upgrade to 0012 re-applies them.

    Hardening PR-A note: 0012 is no longer head (0013_webhook_inbox_retry
    is), so the round-trip targets the 0012 revision explicitly — the
    same columns are asserted at each step as before.
    """
    db_path = tmp_path / "scratch-migration.db"
    url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", url)
    clear_settings_cache()
    cfg = _alembic_config(url)

    command.upgrade(cfg, "0012_provable_memory_receipts")
    sqlite_engine = create_engine(url)
    with sqlite_engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    assert version == "0012_provable_memory_receipts"
    _assert_receipt_columns(
        {c["name"]: c for c in inspect(sqlite_engine).get_columns("memory_records")}
    )

    command.downgrade(cfg, "-1")
    remaining = {
        c["name"] for c in inspect(sqlite_engine).get_columns("memory_records")
    }
    assert not (set(RECEIPT_COLUMNS) & remaining)

    command.upgrade(cfg, "0012_provable_memory_receipts")
    with sqlite_engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    assert version == "0012_provable_memory_receipts"
    _assert_receipt_columns(
        {c["name"]: c for c in inspect(sqlite_engine).get_columns("memory_records")}
    )


@pytest.mark.skipif(
    not USE_POSTGRES, reason="needs MB_TEST_USE_POSTGRES=1 (opt-in Postgres test)"
)
def test_migration_postgres_columns_at_head(api_client):
    """PG mode: conftest built this DB via `alembic upgrade head`, so
    the version row must be at the chain head (the 0012 receipt
    columns ride along) and the five columns must exist with the
    exact names/nullability of §3.2."""
    pg_engine = create_engine(PG_URL)
    with pg_engine.connect() as conn:
        version = conn.execute(
            text("SELECT version_num FROM alembic_version")
        ).scalar_one()
    assert version == _head_revision()
    _assert_receipt_columns(
        {c["name"]: c for c in inspect(pg_engine).get_columns("memory_records")}
    )


# --- case 12: cross-tenant isolation ------------------------------------------


def test_cross_tenant_verify_returns_404(api_client):
    # A second tenant with its own key and memory.
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": "provable-other", "slug": "provable-other"},
        headers=ADMIN_HEADERS,
    )
    assert tenant.status_code == 201, tenant.text
    tenant_id = tenant.json()["id"]
    key = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": "production"},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    other_headers = {"X-MemoryBridge-Key": key.json()["api_key"]}

    other_user = _create_user_token(headers=other_headers)
    stored = _store("Other tenant secret", other_user, headers=other_headers)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]

    # The default tenant's service key presenting the foreign tokens.
    resp = _verify(other_user, session_token)
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "Memory session not found"
    assert "receipt" not in resp.json()
    assert "Other tenant secret" not in resp.text
    assert _audit_count("memory.verify", "not_found") == 1

    # The owner can still verify their own memory.
    owner = _verify(other_user, session_token, headers=other_headers)
    assert owner.status_code == 200, owner.text
    assert owner.json()["status"] == "valid"


# --- case 13: no partial receipt ever surfaces --------------------------------


def test_partial_receipt_never_surfaces(api_client):
    user_token = _create_user_token()
    stored = _store("Partial receipt target", user_token)
    assert stored.status_code == 201, stored.text
    session_token = stored.json()["session_token"]
    record_id = _record().id

    # Manual DB tampering: some-but-not-all receipt columns set.
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).one()
        record.receipt_signature = None
        record.receipt_issued_at = None
        db.commit()
        assert record.receipt_content_sha256 is not None
        assert record.receipt_key_id is not None
        assert record.receipt_algorithm is not None

    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["receipt"] is None
    assert recalled.json()["receipt_status"] == "none"

    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=SERVICE_HEADERS
    )
    assert listed.status_code == 200, listed.text
    entries = [s for s in listed.json()["sessions"] if s["memory_id"] == record_id]
    assert len(entries) == 1
    assert entries[0]["has_receipt"] is False

    verified = _verify(user_token, session_token)
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "tampered"
