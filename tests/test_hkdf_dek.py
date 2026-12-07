"""PR-E: per-tenant HKDF DEKs + rotation CLI.

Pins the version scheme end to end:

* new writes store ``100 + active master version`` (101 under the
  conftest keyring) and recall byte-exact;
* legacy rows (master key used directly, stored version < 100) stay
  readable through decrypt_text AND the full API;
* tenant DEKs are distinct per tenant, distinct from the master key,
  and tenant B's DEK cannot decrypt tenant A's ciphertext even with
  tenant A's AAD (key isolation, not just AAD isolation);
* receipts (which hash plaintext) verify before and after rotation;
* the rotation CLI migrates mixed legacy/HKDF rows, is idempotent,
  dry-run writes nothing, reports undecryptable rows by id without
  touching them, and never prints plaintext or ciphertext;
* a multi-version keyring (masters 1+2, active 2) writes 102 while
  101 and legacy-1 rows still decrypt.
"""

import base64
import os

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import HKDF_OFFSET, clear_settings_cache, get_settings
from app.models import MemoryRecord, User
from app.security import (
    active_key_version,
    decrypt_text,
    derive_tenant_dek,
    encrypt_text,
    encrypt_text_with_version,
    hash_token,
    hkdf_key_version,
)
from scripts.rotate_encryption_keys import main as rotate_main
from scripts.rotate_encryption_keys import rotate
from tests.conftest import (
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
)

MASTER_V1 = b"x" * 32  # conftest ENCRYPTION_KEY


# --- helpers ---------------------------------------------------------------


def _legacy_encrypt(plaintext: str, *, tenant_id: str, user_id: str, master_key: bytes = MASTER_V1) -> str:
    """Pre-PR-E encryption: master key used directly (stored version < 100)."""
    nonce = os.urandom(12)
    aad = f"mb:v1:{tenant_id}:{user_id}".encode("utf-8")
    ct = AESGCM(master_key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return base64.b64encode(nonce + ct).decode("ascii")


def _hkdf_encrypt(plaintext: str, *, tenant_id: str, user_id: str, master_version: int) -> str:
    """HKDF-DEK encryption for an explicit master version (stored 100+n)."""
    dek = derive_tenant_dek(master_version, tenant_id)
    nonce = os.urandom(12)
    aad = f"mb:v1:{tenant_id}:{user_id}".encode("utf-8")
    ct = AESGCM(dek).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return base64.b64encode(nonce + ct).decode("ascii")


def _create_user_token():
    resp = client.post("/v1/auth/token", json={}, headers=SERVICE_HEADERS)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(user_token, summary):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["session_token"]


def _recall(user_token, session_token):
    return client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )


def _verify(user_token, session_token):
    return client.post(
        "/v1/memory/verify",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )


def _record_for_session(session_token):
    with TestingSessionLocal() as db:
        return (
            db.query(MemoryRecord)
            .filter(MemoryRecord.session_token_hash == hash_token(session_token))
            .one()
        )


def _downgrade_to_legacy(record_id, plaintext, *, master_key=MASTER_V1, version=1):
    """Rewrite a row as a pre-PR-E legacy row holding the same plaintext."""
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).filter(MemoryRecord.id == record_id).one()
        record.encrypted_content = _legacy_encrypt(
            plaintext,
            tenant_id=record.tenant_id,
            user_id=record.user_id,
            master_key=master_key,
        )
        record.key_version = version
        db.commit()


def _snapshot_rows():
    with TestingSessionLocal() as db:
        return {
            row.id: (row.encrypted_content, row.key_version, row.updated_at)
            for row in db.query(MemoryRecord).all()
        }


# --- new writes ------------------------------------------------------------


def test_new_writes_use_hkdf_version_101_and_recall_byte_exact(api_client):
    summary = "Per-tenant DEK memory — حافظهٔ دقیق 🔐"
    user_token = _create_user_token()
    session_token = _store(user_token, summary)

    record = _record_for_session(session_token)
    assert record.key_version == 101
    assert record.key_version == hkdf_key_version(get_settings().keyring.active_version)
    assert record.key_version == active_key_version()
    assert summary not in record.encrypted_content

    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == summary


def test_encrypt_text_returns_hkdf_version(api_client):
    packed, version = encrypt_text("direct", tenant_id="tenant-a", user_id="user-a")
    assert version == HKDF_OFFSET + 1
    assert decrypt_text(packed, tenant_id="tenant-a", user_id="user-a", key_version=version) == "direct"
    # Omitted key_version defaults to the active HKDF version.
    assert decrypt_text(packed, tenant_id="tenant-a", user_id="user-a") == "direct"


# --- legacy compatibility ----------------------------------------------------


def test_legacy_ciphertext_decrypts_at_security_level(api_client):
    legacy = _legacy_encrypt("pre-PR-E memory", tenant_id="tenant-a", user_id="user-a")
    assert decrypt_text(legacy, tenant_id="tenant-a", user_id="user-a", key_version=1) == "pre-PR-E memory"


def test_legacy_row_recalls_exact_plaintext_via_api(api_client):
    summary = "Legacy row summary"
    user_token = _create_user_token()
    session_token = _store(user_token, summary)
    record = _record_for_session(session_token)
    _downgrade_to_legacy(record.id, summary)

    assert _record_for_session(session_token).key_version == 1
    recalled = _recall(user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == summary


def test_update_rewrites_legacy_row_at_hkdf_version(api_client):
    user_token = _create_user_token()
    session_token = _store(user_token, "before update")
    record = _record_for_session(session_token)
    _downgrade_to_legacy(record.id, "before update")

    resp = client.put(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": session_token,
            "summary": "after update",
        },
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"] == "after update"
    assert _record_for_session(session_token).key_version == 101


# --- DEK isolation -----------------------------------------------------------


def test_derived_deks_are_distinct_per_tenant_and_not_the_master(api_client):
    dek_a = derive_tenant_dek(1, "tenant-a")
    dek_b = derive_tenant_dek(1, "tenant-b")
    assert len(dek_a) == 32
    assert dek_a != dek_b
    assert dek_a != MASTER_V1
    assert dek_b != MASTER_V1
    # Derivation is deterministic (same inputs, same DEK).
    assert derive_tenant_dek(1, "tenant-a") == dek_a


def test_tenant_b_dek_cannot_decrypt_tenant_a_ciphertext(api_client):
    packed, version = encrypt_text("tenant A secret", tenant_id="tenant-a", user_id="user-a")
    assert version == 101

    # Via the public API surface: wrong tenant_id fails.
    with pytest.raises(InvalidTag):
        decrypt_text(packed, tenant_id="tenant-b", user_id="user-a", key_version=version)

    # Key isolation proper: tenant B's DEK with tenant A's AAD still
    # fails — the keys differ, not only the AAD.
    data = base64.b64decode(packed)
    nonce, ciphertext = data[:12], data[12:]
    with pytest.raises(InvalidTag):
        AESGCM(derive_tenant_dek(1, "tenant-b")).decrypt(
            nonce, ciphertext, b"mb:v1:tenant-a:user-a"
        )
    # And the master key itself cannot decrypt a DEK ciphertext.
    with pytest.raises(InvalidTag):
        AESGCM(MASTER_V1).decrypt(nonce, ciphertext, b"mb:v1:tenant-a:user-a")


def test_unknown_key_versions_fail_closed(api_client):
    packed, _ = encrypt_text("guarded", tenant_id="tenant-a", user_id="user-a")
    for bad_version in (0, 100, 199, 99):
        with pytest.raises(RuntimeError):
            decrypt_text(packed, tenant_id="tenant-a", user_id="user-a", key_version=bad_version)
    with pytest.raises(RuntimeError):
        encrypt_text_with_version(
            "guarded", tenant_id="tenant-a", user_id="user-a", key_version=199
        )
    with pytest.raises(RuntimeError):
        derive_tenant_dek(99, "tenant-a")


def test_master_version_at_or_above_offset_is_rejected(monkeypatch):
    monkeypatch.setenv(
        "ENCRYPTION_KEYS", "100:" + base64.b64encode(b"9" * 32).decode("ascii")
    )
    monkeypatch.delenv("ENCRYPTION_ACTIVE_VERSION", raising=False)
    clear_settings_cache()
    try:
        with pytest.raises(RuntimeError, match="must be < 100"):
            get_settings()
    finally:
        clear_settings_cache()


# --- receipts survive rotation -------------------------------------------------


def test_receipt_verifies_before_and_after_rotation(api_client):
    summary = "Receipt survives re-encryption"
    user_token = _create_user_token()
    session_token = _store(user_token, summary)
    record = _record_for_session(session_token)
    receipt_before = (
        record.receipt_content_sha256,
        record.receipt_signature,
        record.receipt_key_id,
        record.receipt_algorithm,
        record.receipt_issued_at,
    )
    assert all(value is not None for value in receipt_before)

    verified = _verify(user_token, session_token)
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "valid"

    # Simulate a pre-PR-E row, then rotate it back to the HKDF DEK.
    _downgrade_to_legacy(record.id, summary)
    verified = _verify(user_token, session_token)
    assert verified.json()["status"] == "valid"

    report = rotate(TestingSessionLocal)
    assert report.migrated == 1
    assert report.failed == 0

    rotated = _record_for_session(session_token)
    assert rotated.key_version == 101
    assert (
        rotated.receipt_content_sha256,
        rotated.receipt_signature,
        rotated.receipt_key_id,
        rotated.receipt_algorithm,
        rotated.receipt_issued_at,
    ) == receipt_before

    verified = _verify(user_token, session_token)
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "valid"
    assert verified.json()["content_hash_match"] is True
    assert verified.json()["signature_valid"] is True
    assert _recall(user_token, session_token).json()["summary"] == summary


# --- rotation CLI --------------------------------------------------------------


def test_rotation_migrates_mixed_rows_and_is_idempotent(api_client):
    user_token = _create_user_token()
    summaries = {}
    sessions = {}
    for label in ("legacy-one", "hkdf-one", "legacy-two"):
        summary = f"summary for {label}"
        sessions[label] = _store(user_token, summary)
        summaries[label] = summary
    # Two rows become legacy; one stays at the HKDF version.
    for label in ("legacy-one", "legacy-two"):
        record = _record_for_session(sessions[label])
        _downgrade_to_legacy(record.id, summaries[label])

    before = _snapshot_rows()
    assert sorted(kv for _, kv, _ in before.values()) == [1, 1, 101]

    # batch_size=1 forces multiple batches/commits.
    report = rotate(TestingSessionLocal, batch_size=1)
    assert report.target_version == 101
    assert report.total_rows == 3
    assert report.already_at_target == 1
    assert report.migrated == 2
    assert report.failed == 0
    assert report.skipped_concurrent == 0
    assert report.complete is True

    after = _snapshot_rows()
    assert all(kv == 101 for _, kv, _ in after.values())
    # Rotation is not a user edit: updated_at must not move.
    for record_id, (_, _, updated_at) in before.items():
        assert after[record_id][2] == updated_at
    # Plaintexts unchanged, byte-exact via the API.
    for label, session_token in sessions.items():
        recalled = _recall(user_token, session_token)
        assert recalled.status_code == 200, recalled.text
        assert recalled.json()["summary"] == summaries[label]

    # Idempotent: a second run migrates nothing.
    second = rotate(TestingSessionLocal, batch_size=1)
    assert second.migrated == 0
    assert second.already_at_target == 3
    assert second.failed == 0
    assert _snapshot_rows() == after


def test_rotation_dry_run_writes_nothing(api_client, capsys):
    user_token = _create_user_token()
    session_token = _store(user_token, "dry run target")
    record = _record_for_session(session_token)
    _downgrade_to_legacy(record.id, "dry run target")
    before = _snapshot_rows()

    exit_code = rotate_main(["--dry-run"], session_factory=TestingSessionLocal)
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "dry_run=true" in out
    assert "migrated=1" in out
    assert "nothing was written" in out
    # No plaintext or ciphertext in operator output.
    assert "dry run target" not in out
    assert before[record.id][0] not in out

    assert _snapshot_rows() == before
    assert _record_for_session(session_token).key_version == 1


def test_rotation_reports_undecryptable_row_and_skips_it(api_client, capsys):
    user_token = _create_user_token()
    good_session = _store(user_token, "good row")
    bad_session = _store(user_token, "corrupt row")
    good = _record_for_session(good_session)
    bad = _record_for_session(bad_session)
    _downgrade_to_legacy(good.id, "good row")
    _downgrade_to_legacy(bad.id, "corrupt row")

    # Corrupt the bad row's ciphertext (valid base64, broken GCM tag).
    with TestingSessionLocal() as db:
        row = db.query(MemoryRecord).filter(MemoryRecord.id == bad.id).one()
        flipped = "A" if row.encrypted_content[20] != "A" else "B"
        row.encrypted_content = row.encrypted_content[:20] + flipped + row.encrypted_content[21:]
        corrupted = row.encrypted_content
        db.commit()

    exit_code = rotate_main([], session_factory=TestingSessionLocal)
    assert exit_code == 1
    out = capsys.readouterr().out
    assert f"failed id={bad.id}" in out
    assert "migrated=1" in out
    assert "failed=1" in out
    assert "corrupt row" not in out
    assert corrupted not in out

    # Good row migrated; corrupt row byte-identical to before the run.
    assert _record_for_session(good_session).key_version == 101
    bad_after = _record_for_session(bad_session)
    assert bad_after.key_version == 1
    assert bad_after.encrypted_content == corrupted
    assert _recall(user_token, good_session).json()["summary"] == "good row"


def test_rotation_refuses_legacy_or_unknown_targets(api_client):
    with pytest.raises(ValueError):
        rotate(TestingSessionLocal, target_version=1)
    with pytest.raises(ValueError):
        rotate(TestingSessionLocal, target_version=102)  # master 2 not configured
    assert rotate_main(["--target-version", "1"], session_factory=TestingSessionLocal) == 2
    assert rotate_main(["--target-version", "102"], session_factory=TestingSessionLocal) == 2
    assert rotate_main(["--batch-size", "0"], session_factory=TestingSessionLocal) == 2


# --- multi-version keyring -------------------------------------------------------


@pytest.fixture()
def two_master_keyring(monkeypatch):
    monkeypatch.setenv(
        "ENCRYPTION_KEYS",
        "1:"
        + base64.b64encode(b"1" * 32).decode("ascii")
        + ",2:"
        + base64.b64encode(b"2" * 32).decode("ascii"),
    )
    monkeypatch.setenv("ENCRYPTION_ACTIVE_VERSION", "2")
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    # Pepper / service keys / receipt key stay at conftest values so
    # API auth and receipts keep working under the swapped keyring.
    clear_settings_cache()
    yield
    clear_settings_cache()


def test_multi_version_keyring_writes_102_and_reads_101_and_legacy(api_client, two_master_keyring):
    assert get_settings().keyring.active_version == 2

    # New API writes use master 2's DEK -> stored version 102.
    user_token = _create_user_token()
    session_token = _store(user_token, "written under master 2")
    record = _record_for_session(session_token)
    assert record.key_version == 102
    assert _recall(user_token, session_token).json()["summary"] == "written under master 2"

    # Security level: 101 (master-1 DEK) and legacy 1 (master 1 raw)
    # and legacy 2 (master 2 raw) all still decrypt.
    hkdf101 = _hkdf_encrypt("hkdf 101 row", tenant_id="t", user_id="u", master_version=1)
    assert decrypt_text(hkdf101, tenant_id="t", user_id="u", key_version=101) == "hkdf 101 row"
    legacy1 = _legacy_encrypt("legacy 1 row", tenant_id="t", user_id="u", master_key=b"1" * 32)
    assert decrypt_text(legacy1, tenant_id="t", user_id="u", key_version=1) == "legacy 1 row"
    legacy2 = _legacy_encrypt("legacy 2 row", tenant_id="t", user_id="u", master_key=b"2" * 32)
    assert decrypt_text(legacy2, tenant_id="t", user_id="u", key_version=2) == "legacy 2 row"
    # DEKs differ across master versions for the same tenant.
    assert derive_tenant_dek(1, "t") != derive_tenant_dek(2, "t")

    # API level: rows at 101 and legacy 1 recall exactly.
    with TestingSessionLocal() as db:
        user = db.query(User).one()
        for label, ciphertext, version in (
            ("sess-hkdf-101-row-token", _hkdf_encrypt("api 101 row", tenant_id=user.tenant_id, user_id=user.id, master_version=1), 101),
            ("sess-legacy-1-row-token", _legacy_encrypt("api legacy row", tenant_id=user.tenant_id, user_id=user.id, master_key=b"1" * 32), 1),
        ):
            db.add(
                MemoryRecord(
                    tenant_id=user.tenant_id,
                    user_id=user.id,
                    session_token_hash=hash_token(label),
                    encrypted_content=ciphertext,
                    key_version=version,
                )
            )
        db.commit()
    assert _recall(user_token, "sess-hkdf-101-row-token").json()["summary"] == "api 101 row"
    assert _recall(user_token, "sess-legacy-1-row-token").json()["summary"] == "api legacy row"

    # Rotation under this keyring targets 102 and migrates both rows.
    report = rotate(TestingSessionLocal)
    assert report.target_version == 102
    assert report.migrated == 2
    assert report.failed == 0
    versions = sorted(kv for _, kv, _ in _snapshot_rows().values())
    assert versions == [102, 102, 102]
    assert _recall(user_token, "sess-hkdf-101-row-token").json()["summary"] == "api 101 row"
    assert _recall(user_token, "sess-legacy-1-row-token").json()["summary"] == "api legacy row"
