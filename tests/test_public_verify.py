"""Public verify endpoint (POST /v1/memory/public-verify) — no API key.

The caller presents a receipt; the server verifies it against the
CURRENT stored content of the record it names. Follows
tests/test_provable_memory.py + tests/conftest.py patterns (api_client
fixture, SERVICE_HEADERS for the setup calls only — the public calls
carry NO auth header).
"""

import base64
import uuid

import pytest

from app import audit as audit_module
from app.config import clear_settings_cache
from app.models import AuditEvent, MemoryRecord, User
from app.rate_limit import RateLimitConfig, rate_limiter
from app.security import encrypt_text, hash_token
from tests.conftest import (
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
)

K2 = base64.b64encode(b"2" * 32).decode("ascii")

NO_RECEIPT_KEYS = {
    "memory_id",
    "status",
    "content_hash_match",
    "signature_valid",
    "content_sha256",
    "key_id",
    "issued_at",
}
# Keys that must NEVER appear in any public-verify response body.
FORBIDDEN_KEYS = {"summary", "stage", "user_token", "session_token", "tenant_id"}


# --- helpers ---------------------------------------------------------------


def _create_user_token():
    resp = client.post(
        "/v1/auth/token", json={"full_name": "Public Verify User"},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(summary, user_token, stage="onboarding"):
    resp = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary, "stage": stage},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _public_verify(body, headers=None):
    # Deliberately NO auth header: this endpoint takes none.
    return client.post("/v1/memory/public-verify", json=body, headers=headers or {})


def _receipt_body(memory_id, receipt, **overrides):
    body = {
        "memory_id": memory_id,
        "content_sha256": receipt["content_sha256"],
        "signature": receipt["signature"],
        "key_id": receipt["key_id"],
        "issued_at": receipt["issued_at"],
    }
    if "algorithm" in receipt:
        body["algorithm"] = receipt["algorithm"]
    body.update(overrides)
    return body


def _record():
    with TestingSessionLocal() as db:
        return db.query(MemoryRecord).one()


def _record_by_id(record_id):
    with TestingSessionLocal() as db:
        return db.query(MemoryRecord).filter(MemoryRecord.id == record_id).one()


def _audit_rows(action, outcome):
    audit_module.flush_audit(timeout=10)
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .all()
        )


def _assert_no_leak(body):
    assert not (set(body) & FORBIDDEN_KEYS), set(body) & FORBIDDEN_KEYS
    assert set(body) == NO_RECEIPT_KEYS, set(body) ^ NO_RECEIPT_KEYS
    for value in body.values():
        if isinstance(value, str):
            assert "Public verify" not in value  # no content echoes


# --- valid -----------------------------------------------------------------


def test_public_verify_valid(api_client):
    summary = "Public verify me, please"
    stored = _store(summary, _create_user_token())
    record_id = _record().id

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "valid"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is True
    assert body["memory_id"] == record_id
    # Echoes the SUPPLIED receipt fields.
    assert body["content_sha256"] == stored["receipt"]["content_sha256"]
    assert body["key_id"] == stored["receipt"]["key_id"]
    assert body["issued_at"] == stored["receipt"]["issued_at"]
    _assert_no_leak(body)

    rows = _audit_rows("memory.public_verify", "valid")
    assert len(rows) == 1
    assert rows[0].tenant_id == _record().tenant_id
    assert rows[0].actor_type == "public"
    assert rows[0].actor_id is None
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id == record_id


def test_public_verify_valid_without_algorithm_field(api_client):
    """algorithm is optional and defaults to hmac-sha256-v1."""
    stored = _store("Default algorithm", _create_user_token())
    record_id = _record().id
    body = _receipt_body(record_id, stored["receipt"])
    del body["algorithm"]

    resp = _public_verify(body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "valid"


def test_public_verify_unexpected_algorithm_is_tampered(api_client):
    stored = _store("Wrong algorithm", _create_user_token())
    record_id = _record().id
    body = _receipt_body(record_id, stored["receipt"], algorithm="hmac-sha256-v2")

    resp = _public_verify(body)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is False
    _assert_no_leak(body)


# --- tamper ----------------------------------------------------------------


def test_public_verify_tampered_signature(api_client):
    stored = _store("Signature tamper target", _create_user_token())
    record_id = _record().id
    sig = stored["receipt"]["signature"]
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert flipped != sig

    resp = _public_verify(_receipt_body(record_id, stored["receipt"], signature=flipped))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is False
    assert body["content_sha256"] == stored["receipt"]["content_sha256"]
    assert _audit_rows("memory.public_verify", "tampered")


def test_public_verify_tampered_content(api_client):
    stored = _store("Untampered original summary", _create_user_token())
    record_id = _record().id
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).one()
        encrypted, _ = encrypt_text(
            "A completely different summary",
            tenant_id=record.tenant_id,
            user_id=record.user_id,
        )
        record.encrypted_content = encrypted
        db.commit()

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is False
    # Canonical string is built from the STORED (here supplied) hash,
    # so the supplied signature still validates against it.
    assert body["signature_valid"] is True
    assert _audit_rows("memory.public_verify", "tampered")


def test_public_verify_tampered_hash_field(api_client):
    stored = _store("Hash field tamper target", _create_user_token())
    record_id = _record().id
    digest = stored["receipt"]["content_sha256"]
    flipped = ("0" if digest[0] != "0" else "1") + digest[1:]
    assert flipped != digest

    resp = _public_verify(
        _receipt_body(record_id, stored["receipt"], content_sha256=flipped)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["content_hash_match"] is False
    assert body["signature_valid"] is False
    # Echoes the SUPPLIED (flipped) hash, not the stored one.
    assert body["content_sha256"] == flipped


def test_public_verify_receipt_transplant_is_tampered(api_client):
    user_token = _create_user_token()
    stored_a = _store("Memory A content", user_token)
    stored_b = _store("Memory B content", user_token)
    with TestingSessionLocal() as db:
        ids = [r.id for r in db.query(MemoryRecord).order_by(MemoryRecord.created_at).all()]
    assert len(ids) == 2
    id_a, id_b = ids

    # A's receipt presented with B's memory_id.
    resp = _public_verify(_receipt_body(id_b, stored_a["receipt"]))
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "tampered"

    # And B's receipt with A's id.
    resp = _public_verify(_receipt_body(id_a, stored_b["receipt"]))
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "tampered"


# --- no_receipt ------------------------------------------------------------


def test_public_verify_unknown_memory_id_is_no_receipt(api_client):
    stored = _store("Some memory", _create_user_token())
    record_id = _record().id
    unknown_id = str(uuid.uuid4())
    assert unknown_id != record_id

    resp = _public_verify(_receipt_body(unknown_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "no_receipt"
    assert body["content_hash_match"] is None
    assert body["signature_valid"] is None
    assert body["content_sha256"] is None
    assert body["key_id"] is None
    assert body["issued_at"] is None
    _assert_no_leak(body)

    # No audit row: nothing to attribute an unknown id to.
    assert _audit_rows("memory.public_verify", "no_receipt") == []


def test_public_verify_receipt_less_record_is_no_receipt(api_client):
    user_token = _create_user_token()
    session_token = "sess_public_verify_no_receipt"
    with TestingSessionLocal() as db:
        user = db.query(User).one()
        encrypted, key_version = encrypt_text(
            "Pre-feature memory content", tenant_id=user.tenant_id, user_id=user.id
        )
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
        for column in (
            "receipt_content_sha256",
            "receipt_signature",
            "receipt_key_id",
            "receipt_algorithm",
            "receipt_issued_at",
        ):
            assert getattr(record, column) is None

    # A well-formed but fabricated receipt for a receipt-less record.
    fake_receipt = {
        "content_sha256": "a" * 64,
        "signature": "b" * 64,
        "key_id": "receipt-v1",
        "algorithm": "hmac-sha256-v1",
        "issued_at": "2026-01-01T00:00:00.000000Z",
    }
    resp = _public_verify(_receipt_body(record_id, fake_receipt))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "no_receipt"
    assert body["content_hash_match"] is None
    assert body["signature_valid"] is None
    assert body["content_sha256"] is None
    assert body["key_id"] is None
    assert body["issued_at"] is None
    _assert_no_leak(body)

    # This one IS audited (a record was found), with the record's tenant.
    rows = _audit_rows("memory.public_verify", "no_receipt")
    assert len(rows) == 1
    assert rows[0].tenant_id == _record_by_id(record_id).tenant_id
    assert rows[0].resource_id == record_id


def test_public_verify_unknown_and_receipt_less_bodies_match(api_client):
    """No oracle: unknown id and receipt-less record return the same
    no_receipt body, modulo the echoed memory_id (which necessarily
    differs — it is the id under test)."""
    stored = _store("Oracle check memory", _create_user_token())
    unknown_body = _public_verify(
        _receipt_body(str(uuid.uuid4()), stored["receipt"])
    ).json()

    user_token = _create_user_token()
    session_token = "sess_public_verify_oracle"
    with TestingSessionLocal() as db:
        user = db.query(User).filter(User.id != _record().user_id).one()
        encrypted, key_version = encrypt_text(
            "Pre-feature oracle content", tenant_id=user.tenant_id, user_id=user.id
        )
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

    receipt_less_body = _public_verify(
        _receipt_body(record_id, stored["receipt"])
    ).json()

    assert unknown_body["status"] == receipt_less_body["status"] == "no_receipt"
    for key in NO_RECEIPT_KEYS - {"memory_id", "status"}:
        assert unknown_body[key] is None, key
        assert receipt_less_body[key] is None, key


# --- key_unknown / key unset -----------------------------------------------


def test_public_verify_key_unknown(monkeypatch, api_client):
    stored = _store("Key unknown target", _create_user_token())
    record_id = _record().id

    # Drop version 1 from the keyring (same pattern as the rotation
    # test): keys 2:<k2> only. The stored receipt is receipt-v1.
    monkeypatch.setenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", f"2:{K2}")
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "key_unknown"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is None
    assert body["key_id"] == "receipt-v1"
    _assert_no_leak(body)
    assert _audit_rows("memory.public_verify", "key_unknown")


def test_public_verify_key_unknown_for_unparseable_key_id(api_client):
    """Any non-empty key_id string is accepted by validation; one that
    is not receipt-v{n} resolves to key_unknown, not a 422."""
    stored = _store("Weird key id target", _create_user_token())
    record_id = _record().id

    resp = _public_verify(
        _receipt_body(record_id, stored["receipt"], key_id="not-a-version")
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "key_unknown"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is None


def test_public_verify_key_unset_returns_503(monkeypatch, api_client):
    stored = _store("Key unset target", _create_user_token())
    record_id = _record().id

    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEY", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_KEYS", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_RECEIPT_SIGNING_ACTIVE_VERSION", raising=False)
    clear_settings_cache()

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"]["error"] == "receipt_signing_unavailable"
    # No audit row: no record/tenant is known at the 503 check.
    assert _audit_rows("memory.public_verify", "receipt_signing_unavailable") == []


# --- decrypt failure ---------------------------------------------------------


def test_public_verify_decrypt_failure_is_unverifiable_not_500(api_client):
    # External-auditor finding (10 Dec 2026): a verdict endpoint must
    # answer with a verdict. Undecryptable stored content returns
    # 200 "unverifiable" — never 500, never "tampered" (tampering
    # means readable content failed its receipt).
    stored = _store("Decrypt error target", _create_user_token())
    record_id = _record().id
    with TestingSessionLocal() as db:
        record = db.query(MemoryRecord).one()
        record.encrypted_content = "not-valid-ciphertext"
        db.commit()

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "unverifiable"
    assert body["content_hash_match"] is False
    assert body["signature_valid"] is False
    _assert_no_leak(body)
    assert _audit_rows("memory.public_verify", "unverifiable")


# --- validation (422) --------------------------------------------------------


@pytest.mark.parametrize(
    "override",
    [
        {"memory_id": "not-a-uuid"},
        {"content_sha256": "abc"},  # too short
        {"content_sha256": "A" * 64},  # uppercase hex is not lowercase hex
        {"content_sha256": "g" * 64},  # not hex at all
        {"signature": "0" * 63},  # one char short
        {"key_id": ""},  # empty key_id
        {"issued_at": "not-a-date"},
        {"issued_at": "2026-13-45T99:99:99Z"},  # unparseable date
    ],
)
def test_public_verify_malformed_request_is_422(api_client, override):
    stored = _store("Validation target", _create_user_token())
    record_id = _record().id
    body = _receipt_body(record_id, stored["receipt"])
    body.update(override)

    resp = _public_verify(body)
    assert resp.status_code == 422, resp.text


def test_public_verify_missing_field_is_422(api_client):
    stored = _store("Missing field target", _create_user_token())
    record_id = _record().id
    body = _receipt_body(record_id, stored["receipt"])
    del body["signature"]

    resp = _public_verify(body)
    assert resp.status_code == 422, resp.text


# --- rate limit --------------------------------------------------------------


def test_public_verify_rate_limited(api_client):
    """>120 calls from one IP -> 429 with Retry-After.

    conftest sets the shared limiter to 1000 req/60s for the suite, so
    this test temporarily narrows the live limiter to the 120 req/60s
    default the endpoint is specified against, and restores it after.
    """
    stored = _store("Rate limit target", _create_user_token())
    receipt = stored["receipt"]
    original_config = rate_limiter.config
    try:
        rate_limiter.config = RateLimitConfig(requests=120, window_seconds=60)
        rate_limiter.reset()
        last = None
        for _ in range(121):
            last = _public_verify(_receipt_body(str(uuid.uuid4()), receipt))
        assert last.status_code == 429, last.text
        assert "Retry-After" in last.headers
        assert last.json()["detail"] == "Rate limit exceeded"
    finally:
        rate_limiter.config = original_config
        rate_limiter.reset()

# --- superseded --------------------------------------------------------------
#
# A genuine receipt presented after the memory was legitimately updated
# is "superseded", not "tampered": the signature proves the server
# issued it, and it still proves the issuance-time content. Real
# tampering stays "tampered" (flipped signature below; content changed
# under the CURRENT receipt is test_public_verify_tampered_content).


def _update(user_token, session_token, summary):
    resp = client.put(
        "/v1/memory/update",
        json={
            "user_token": user_token,
            "session_token": session_token,
            "summary": summary,
        },
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_public_verify_old_receipt_after_update_is_superseded(api_client):
    user_token = _create_user_token()
    stored = _store("Original allergy note", user_token)
    record_id = _record().id
    updated = _update(user_token, stored["session_token"], "Updated allergy note")
    assert (
        updated["receipt"]["content_sha256"]
        != stored["receipt"]["content_sha256"]
    )

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "superseded"
    assert body["signature_valid"] is True
    assert body["content_hash_match"] is False
    assert _audit_rows("memory.public_verify", "superseded")

    # The current receipt still verifies valid.
    resp = _public_verify(_receipt_body(record_id, updated["receipt"]))
    assert resp.json()["status"] == "valid"


def test_public_verify_superseded_receipt_with_flipped_signature_is_tampered(
    api_client,
):
    user_token = _create_user_token()
    stored = _store("Before the update", user_token)
    record_id = _record().id
    _update(user_token, stored["session_token"], "After the update")

    sig = stored["receipt"]["signature"]
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    resp = _public_verify(
        _receipt_body(record_id, stored["receipt"], signature=flipped)
    )
    body = resp.json()
    assert body["status"] == "tampered"
    assert body["signature_valid"] is False


def test_public_verify_update_back_to_same_text_old_receipt_is_valid(api_client):
    user_token = _create_user_token()
    stored = _store("Same text throughout", user_token)
    record_id = _record().id
    _update(user_token, stored["session_token"], "Different text")
    _update(user_token, stored["session_token"], "Same text throughout")

    resp = _public_verify(_receipt_body(record_id, stored["receipt"]))
    body = resp.json()
    # The content matches what the old receipt attests again.
    assert body["status"] == "valid"
    assert body["content_hash_match"] is True
    assert body["signature_valid"] is True
