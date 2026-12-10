"""Decrypt failure on the verify endpoints returns a structured verdict.

External-auditor finding (10 Dec 2026): public-verify answered HTTP 500
when the stored row could not be decrypted. A verdict endpoint must
answer with a verdict: ``unverifiable`` (200, both booleans false) —
distinct from ``tampered`` (readable content that fails its receipt).
The authed verify path follows the same contract. Recall/store keep
their 500: there the content itself cannot be served.

Corruption is simulated the honest way: the stored ciphertext is
replaced with undecryptable bytes directly in the test database, the
same state a corrupted production row would present.
"""

from app.models import MemoryRecord
from tests.conftest import SERVICE_HEADERS, TestingSessionLocal, api_client, client  # noqa: F401


def _create_user_token():
    resp = client.post(
        "/v1/auth/token",
        json={"full_name": "Unverifiable User"},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(summary, user_token):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary, "stage": "onboarding"},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _only_record_id():
    db = TestingSessionLocal()
    try:
        return db.query(MemoryRecord).one().id
    finally:
        db.close()


def _corrupt_ciphertext(memory_id):
    db = TestingSessionLocal()
    try:
        record = db.query(MemoryRecord).filter(MemoryRecord.id == memory_id).one()
        record.encrypted_content = "corrupted-not-valid-ciphertext"
        db.commit()
    finally:
        db.close()


def _receipt_body(memory_id, receipt):
    return {
        "memory_id": memory_id,
        "content_sha256": receipt["content_sha256"],
        "signature": receipt["signature"],
        "key_id": receipt["key_id"],
        "issued_at": receipt["issued_at"],
    }


def test_public_verify_decrypt_failure_returns_unverifiable_not_500(api_client):
    user_token = _create_user_token()
    stored = _store("content that will become unreadable", user_token)
    memory_id = _only_record_id()
    receipt = stored["receipt"]
    assert receipt is not None

    # Control: before corruption the genuine receipt verifies.
    ok = client.post("/v1/memory/public-verify", json=_receipt_body(memory_id, receipt))
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "valid"

    _corrupt_ciphertext(memory_id)

    resp = client.post(
        "/v1/memory/public-verify", json=_receipt_body(memory_id, receipt)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "unverifiable"
    assert body["content_hash_match"] is False
    assert body["signature_valid"] is False
    # No content or tenant material leaks in the verdict body.
    assert "summary" not in body
    assert "tenant_id" not in body


def test_authed_verify_decrypt_failure_returns_unverifiable_not_500(api_client):
    user_token = _create_user_token()
    stored = _store("authed content that will become unreadable", user_token)
    session_token = stored["session_token"]

    _corrupt_ciphertext(_only_record_id())

    resp = client.post(
        "/v1/memory/verify",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "unverifiable"
    assert body["content_hash_match"] is False
    assert body["signature_valid"] is False


def test_recall_still_500_on_decrypt_failure(api_client):
    """Recall serves content; unreadable content stays a 500 there."""
    user_token = _create_user_token()
    stored = _store("recall content that will become unreadable", user_token)
    _corrupt_ciphertext(_only_record_id())

    resp = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": stored["session_token"]},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 500, resp.text
