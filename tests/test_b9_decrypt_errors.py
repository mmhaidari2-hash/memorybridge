"""B9-ADMIN (Phase B Wave 1, G8): decrypt-error 500 branches + empty update.

Both places where a corrupt ciphertext / wrong key version becomes a
500 were uncovered (routers/memory.py:316-319 store-replay and
:477-480 recall), as was the empty-update 400 (:501). The tests
corrupt the stored row in the test DB — flipping one base64 character
mid-ciphertext keeps the value decodable but breaks the AES-GCM tag,
which is the realistic corruption — and assert the 500 plus exactly
one ``decrypt_error`` audit row carrying the record id. A second
corruption vector (key_version pointing at a version the keyring does
not have) pins the key-version half of the same except blocks.
"""

from app import audit as audit_module
from app.database import get_db, set_session_factory
from app.models import AuditEvent, MemoryRecord
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_402_audit._bind_conftest_db.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _make_tenant_key(slug):
    tenant = client.post(
        "/v1/admin/tenants",
        json={"name": slug, "slug": slug},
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
    return {"X-MemoryBridge-Key": key.json()["api_key"]}, tenant_id


def _new_user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store_one(headers, user_token, summary="g8 probe memory"):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["session_token"]


def _record_for_session(session_token):
    from app.security import hash_token

    with TestingSessionLocal() as db:
        record = (
            db.query(MemoryRecord)
            .filter(MemoryRecord.session_token_hash == hash_token(session_token))
            .one()
        )
        return record.id, record.encrypted_content, record.key_version


def _corrupt_ciphertext(record_id, encrypted_content):
    """Flip one base64 character mid-ciphertext: still valid base64,
    but the AES-GCM tag no longer verifies."""
    assert len(encrypted_content) > 30
    flipped = "A" if encrypted_content[20] != "A" else "B"
    corrupted = encrypted_content[:20] + flipped + encrypted_content[21:]
    assert corrupted != encrypted_content
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).filter(MemoryRecord.id == record_id).one()
        record.encrypted_content = corrupted
        db.commit()


def _set_key_version(record_id, version):
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).filter(MemoryRecord.id == record_id).one()
        record.key_version = version
        db.commit()


def _audit_rows(action, outcome):
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .all()
        )


# --- recall: corrupt ciphertext -> 500 + decrypt_error -----------------------


def test_recall_corrupt_ciphertext_returns_500_with_decrypt_error_audit(api_client):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("g8-recall-corrupt")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token, summary="secret summary here")
    record_id, encrypted_content, _ = _record_for_session(session_token)
    _corrupt_ciphertext(record_id, encrypted_content)

    resp = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Unable to decrypt memory"
    assert "secret summary here" not in resp.text

    rows = _audit_rows("memory.recall", "decrypt_error")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == tenant_id
    assert row.actor_type == "service_key"
    assert row.resource_type == "memory"
    assert row.resource_id == record_id


def test_recall_unknown_key_version_returns_500_with_decrypt_error_audit(api_client):
    """The stored key_version names a version the keyring does not
    have (the rotate-the-keyring-away half of G8): decrypt raises
    before any byte is touched, same 500 + decrypt_error row."""
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("g8-recall-keyver")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)
    record_id, _, _ = _record_for_session(session_token)
    _set_key_version(record_id, 99)

    resp = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"] == "Unable to decrypt memory"

    rows = _audit_rows("memory.recall", "decrypt_error")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_id == record_id


# --- store replay: corrupt ciphertext -> 500 + decrypt_error -----------------


def test_store_replay_corrupt_ciphertext_returns_500_with_decrypt_error_audit(
    api_client,
):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("g8-replay-corrupt")
    user_token = _new_user_token(headers)
    payload = {"user_token": user_token, "summary": "replay me", "stage": "onboarding"}
    first = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "g8-replay-key-001"},
    )
    assert first.status_code == 201, first.text
    session_token = first.json()["session_token"]
    record_id, encrypted_content, _ = _record_for_session(session_token)
    _corrupt_ciphertext(record_id, encrypted_content)

    replay = client.post(
        "/v1/memory/store",
        json=payload,
        headers={**headers, "Idempotency-Key": "g8-replay-key-001"},
    )
    assert replay.status_code == 500, replay.text
    assert replay.json()["detail"] == "Unable to decrypt memory"
    assert "replay me" not in replay.text

    rows = _audit_rows("memory.store", "decrypt_error")
    assert len(rows) == 1
    assert rows[0].tenant_id == tenant_id
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id == record_id
    # The replay wrote no duplicate-success row for the corrupt record.
    assert _audit_rows("memory.store", "duplicate") == []


# --- empty update -> 400 -----------------------------------------------------


def test_empty_update_returns_400(api_client):
    _bind_conftest_db()
    headers, tenant_id = _make_tenant_key("g8-empty-update")
    user_token = _new_user_token(headers)
    session_token = _store_one(headers, user_token)

    resp = client.put(
        "/v1/memory/update",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"] == "Nothing to update"
    # The 400 fires before metering/resolution, so it writes no audit row.
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        assert (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "memory.update")
            .count()
            == 0
        )
