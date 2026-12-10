"""Setting TOKEN_HASH_PEPPER must not break stored hashes (dual lookup).

External-auditor finding (10 Dec 2026): production ran with
TOKEN_HASH_PEPPER unset, so user/session token hashes, v2 API-key
hashes and recovery-code hashes were written with the deterministic
legacy fallback pepper. Setting the env pepper naively would break
every one of them. The fix: lookups try the current pepper first,
then the legacy pepper, and a legacy match is opportunistically
rehashed to the current pepper.

These tests write legacy-pepper rows directly (exactly what the
pre-pepper production wrote) while the test env pepper is set, then
prove the data still works and migrates.
"""

import base64
import hashlib
import hmac

from app.config import (
    _legacy_pepper,
    clear_settings_cache,
    get_settings,
    hash_service_api_key,
    token_hash_peppers,
)
from app.models import MemoryRecord, ServiceApiKey, User
from app.recovery_codes import hash_recovery_code, verify_recovery_code
from app.security import hash_token, hash_token_candidates
from tests.conftest import SERVICE_HEADERS, TestingSessionLocal, api_client, client  # noqa: F401

PEPPER_B64 = base64.b64encode(b"p" * 32).decode("ascii")


def _legacy_token_hash(token: str) -> str:
    return hmac.new(_legacy_pepper(), token.encode("utf-8"), hashlib.sha256).hexdigest()


def _legacy_key_hash(key: str) -> str:
    return hmac.new(_legacy_pepper(), key.encode("utf-8"), hashlib.sha256).hexdigest()


def _create_user_token():
    resp = client.post(
        "/v1/auth/token",
        json={"full_name": "Pepper User"},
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


def _downgrade_hashes_to_legacy(user_token, session_token):
    """Rewrite the stored hashes as the pre-pepper production wrote them."""
    db = TestingSessionLocal()
    try:
        user = db.query(User).one()
        user.user_token_hash = _legacy_token_hash(user_token)
        record = db.query(MemoryRecord).one()
        record.session_token_hash = _legacy_token_hash(session_token)
        db.commit()
    finally:
        db.close()


def test_legacy_pepper_is_the_unset_env_fallback(monkeypatch):
    monkeypatch.delenv("TOKEN_HASH_PEPPER", raising=False)
    clear_settings_cache()
    try:
        assert get_settings().token_hash_pepper == _legacy_pepper()
        assert token_hash_peppers() == [_legacy_pepper()]
        assert hash_token("some-token") == _legacy_token_hash("some-token")
        assert hash_token_candidates("some-token") == [_legacy_token_hash("some-token")]
    finally:
        monkeypatch.setenv("TOKEN_HASH_PEPPER", PEPPER_B64)
        clear_settings_cache()


def test_legacy_user_and_session_hashes_still_recall_and_migrate(api_client):
    user_token = _create_user_token()
    stored = _store("pepper transition content", user_token)
    session_token = stored["session_token"]

    _downgrade_hashes_to_legacy(user_token, session_token)

    resp = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["summary"] == "pepper transition content"

    # The legacy matches were rehashed to the current pepper.
    db = TestingSessionLocal()
    try:
        assert db.query(User).one().user_token_hash == hash_token(user_token)
        assert (
            db.query(MemoryRecord).one().session_token_hash
            == hash_token(session_token)
        )
    finally:
        db.close()


def test_wrong_token_still_404_under_dual_lookup(api_client):
    user_token = _create_user_token()
    stored = _store("content", user_token)
    _downgrade_hashes_to_legacy(user_token, stored["session_token"])

    resp = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": "wrong-session-token"},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 404, resp.text


def test_legacy_v2_api_key_still_authenticates_and_migrates(api_client):
    # A tenant + DB key exactly as issued before the pepper was set.
    signup = client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Pepper Co",
            "slug": "pepper-co",
            "email": "pepper@example.com",
            "plan_code": "free",
        },
    )
    assert signup.status_code == 201, signup.text
    api_key = signup.json()["api_key"]

    db = TestingSessionLocal()
    try:
        row = db.query(ServiceApiKey).one()
        row.key_hash = _legacy_key_hash(api_key)
        row.key_hash_version = 2
        db.commit()
    finally:
        db.close()

    # Store auto-creates the user, so a 201 proves the legacy-pepper
    # key authenticated (a failed auth would be 401).
    resp = client.post(
        "/v1/memory/store",
        json={
            "user_token": "pepper-list-user-0001",
            "summary": "stored with a legacy-pepper key",
            "stage": "onboarding",
        },
        headers={"X-MemoryBridge-Key": api_key},
    )
    assert resp.status_code == 201, resp.text

    db = TestingSessionLocal()
    try:
        assert db.query(ServiceApiKey).one().key_hash == hash_service_api_key(api_key)
    finally:
        db.close()

    bad = client.post(
        "/v1/memory/list",
        json={"user_token": "pepper-list-user-0001"},
        headers={"X-MemoryBridge-Key": "mbs_wrong_key_value_000000000000"},
    )
    assert bad.status_code == 401, bad.text


def test_legacy_recovery_code_hash_still_verifies():
    code = "ABCD-EFGH-IJKL-MNOP"
    legacy_hash = hmac.new(
        _legacy_pepper(),
        b"mb-recovery-v1:" + code.replace("-", "").lower().encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    assert verify_recovery_code(code, legacy_hash)
    assert verify_recovery_code(code, hash_recovery_code(code))
    assert not verify_recovery_code("WXYZ-WXYZ-WXYZ-WXYZ", legacy_hash)
