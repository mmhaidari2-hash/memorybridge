"""B6 key-recovery tests (Piece D).

Covers the full start -> prove -> complete/cancel flow through the
public API only (tenants are created via POST /v1/billing/signup, so
signup issuance is exercised too). Time travel (24h delay, 15min
lock) is done with direct DB updates — freezegun is not in
requirements.txt.

Audit assertions use ``flush_audit`` (see test_402_audit.py): the
audit worker writes asynchronously, so rows are only asserted after
the queue has drained.

DB access note: every direct DB read/update opens a FRESH
``TestingSessionLocal()`` session (the same pattern test_402_audit.py
uses). The conftest ``db_session`` fixture session is created before
the API calls in a test, and on this repo's shared in-memory SQLite
(StaticPool, one connection) such a pre-created session goes stale:
it keeps returning 0 rows for rows the API has committed, and neither
``rollback()`` nor ``expire_all()`` nor ``flush_audit()`` un-sticks
it, while a session opened after the API call sees the data. Verified
empirically (scratch test, since removed). Fresh sessions per access
are therefore the honest way to do the DB assertions here.
"""

import re
import uuid
from contextlib import contextmanager
from datetime import timedelta

from app import audit as audit_module
from app.database import get_db, set_session_factory
from app.models import (
    AuditEvent,
    KeyRecoveryRequest,
    RecoveryCode,
    ServiceApiKey,
    utc_now,
)
from app.recovery_codes import hash_recovery_code
from main import app
from tests.conftest import (
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

CODE_RE = re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
# Non-hex letters: can never match an issued code, so it is guaranteed wrong.
WRONG_CODE = "ZZZZ-ZZZZ-ZZZZ-ZZZZ"


# --- helpers ----------------------------------------------------------------


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_402_audit._bind_conftest_db: other test
    modules rebind the shared session factory at import/reset time,
    and conftest's ``api_client`` fixture does not rebind it — so
    without this, the background audit worker would write into
    whichever module's database was bound last. Draining the queue
    first lets any item queued by an earlier test land in that
    test's own database instead of this one.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


@contextmanager
def _db():
    """A fresh DB session (see module docstring: never reuse a session
    created before the API calls under test)."""
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def _signup(slug):
    """Create a tenant via the public signup endpoint.

    Returns the signup response body (api_key, key_id, recovery_codes).
    """
    resp = client.post(
        "/v1/billing/signup",
        json={
            "company_name": f"Recovery {slug}",
            "slug": slug,
            "email": f"{slug}@example.com",
            "plan_code": "free",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _slug():
    return f"kr-{uuid.uuid4().hex[:12]}"


def _start(slug, key_id):
    return client.post(
        "/v1/key-recovery/start", json={"slug": slug, "key_id": key_id}
    )


def _prove(request_id, code):
    return client.post(
        f"/v1/key-recovery/{request_id}/prove", json={"code": code}
    )


def _cancel(request_id, headers=None, code=None):
    body = {} if code is None else {"code": code}
    return client.post(
        f"/v1/key-recovery/{request_id}/cancel",
        json=body,
        headers=headers or {},
    )


def _complete(request_id):
    return client.post(f"/v1/key-recovery/{request_id}/complete")


def _status(request_id):
    return client.get(f"/v1/key-recovery/{request_id}")


def _set_available_at_past(request_id):
    """Move a request's 24h delay into the past (DB time travel)."""
    with _db() as db:
        req = (
            db.query(KeyRecoveryRequest)
            .filter(KeyRecoveryRequest.id == request_id)
            .one()
        )
        req.available_at = utc_now() - timedelta(hours=1)
        db.commit()


def _set_locked_until_past(request_id):
    """Move a request's lockout into the past (DB time travel)."""
    with _db() as db:
        req = (
            db.query(KeyRecoveryRequest)
            .filter(KeyRecoveryRequest.id == request_id)
            .one()
        )
        req.locked_until = utc_now() - timedelta(minutes=1)
        db.commit()


def _revoke_key(key_id):
    with _db() as db:
        key = db.query(ServiceApiKey).filter(ServiceApiKey.id == key_id).one()
        key.status = "revoked"
        db.commit()


def _audit_rows(action, outcome, tenant_id):
    assert audit_module.flush_audit(timeout=5) is True
    with _db() as db:
        return (
            db.query(AuditEvent)
            .filter(
                AuditEvent.action == action,
                AuditEvent.outcome == outcome,
                AuditEvent.tenant_id == tenant_id,
            )
            .all()
        )


def _store_memory(api_key, summary):
    """Store one memory with ``api_key``; returns (user_token, session_token)."""
    headers = {"X-MemoryBridge-Key": api_key}
    token = client.post("/v1/auth/token", json={}, headers=headers)
    assert token.status_code == 201, token.text
    user_token = token.json()["user_token"]
    stored = client.post(
        "/v1/memory/store",
        json={"user_token": user_token, "summary": summary},
        headers=headers,
    )
    assert stored.status_code == 201, stored.text
    return user_token, stored.json()["session_token"]


def _recover_to_new_key(slug, signup_body, code_index=0):
    """Run start -> prove -> (time travel) -> complete; return complete body."""
    start = _start(slug, signup_body["key_id"])
    assert start.status_code == 201, start.text
    prove = _prove(
        start.json()["recovery_request_id"],
        signup_body["recovery_codes"][code_index],
    )
    assert prove.status_code == 200, prove.text
    assert prove.json()["status"] == "pending_delay"
    _set_available_at_past(start.json()["recovery_request_id"])
    done = _complete(start.json()["recovery_request_id"])
    assert done.status_code == 200, done.text
    return done.json()


# --- 1. signup issuance ------------------------------------------------------


def test_signup_returns_key_id_and_eight_hashed_codes(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)

    # key_id is a UUID matching the created ServiceApiKey row.
    key_uuid = uuid.UUID(body["key_id"])
    assert str(key_uuid) == body["key_id"]
    with _db() as db:
        key = (
            db.query(ServiceApiKey)
            .filter(ServiceApiKey.id == body["key_id"])
            .one()
        )
        assert key.tenant_id == body["tenant_id"]
        assert key.status == "active"

    # Exactly 8 codes, all in XXXX-XXXX-XXXX-XXXX (uppercase hex) format.
    codes = body["recovery_codes"]
    assert len(codes) == 8
    assert len(set(codes)) == 8  # all distinct
    for code in codes:
        assert CODE_RE.match(code), code

    # The DB stores ONLY hashes: every stored code_hash is the HMAC of
    # one returned plaintext code, and no plaintext code appears
    # anywhere in the stored rows.
    with _db() as db:
        rows = (
            db.query(RecoveryCode)
            .filter(RecoveryCode.tenant_id == body["tenant_id"])
            .all()
        )
        assert len(rows) == 8
        stored_hashes = {row.code_hash for row in rows}
        assert stored_hashes == {hash_recovery_code(c) for c in codes}
        for row in rows:
            assert row.used_at is None
            assert row.superseded_at is None
            for code in codes:
                assert code not in row.code_hash
                assert code not in row.id


# --- 2. start: oracle-free 404s + idempotency + revoked key -----------------


def test_start_wrong_slug_or_key_id_404_identical_and_idempotent(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)

    wrong_slug = _start("no-such-tenant", body["key_id"])
    assert wrong_slug.status_code == 404
    wrong_key = _start(slug, str(uuid.uuid4()))
    assert wrong_key.status_code == 404
    # No oracle: the two 404 bodies are identical.
    assert wrong_slug.json() == wrong_key.json()
    assert wrong_slug.json() == {"detail": "Recovery request not found"}

    first = _start(slug, body["key_id"])
    assert first.status_code == 201, first.text
    assert first.json()["status"] == "awaiting_code"
    request_id = first.json()["recovery_request_id"]

    # Second start returns the SAME request id (idempotent per key).
    second = _start(slug, body["key_id"])
    assert second.status_code == 201, second.text
    assert second.json()["recovery_request_id"] == request_id

    # Start for a revoked key -> 404 (same body, no oracle).
    _revoke_key(body["key_id"])
    revoked = _start(slug, body["key_id"])
    assert revoked.status_code == 404
    assert revoked.json() == {"detail": "Recovery request not found"}


# --- 3. prove: wrong codes count down, 5th locks, locked proves don't count -


def test_prove_wrong_codes_count_down_then_lock(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    for expected_remaining in (4, 3, 2, 1):
        resp = _prove(request_id, WRONG_CODE)
        assert resp.status_code == 401, resp.text
        assert resp.json()["detail"]["error"] == "invalid_recovery_code"
        assert resp.json()["detail"]["attempts_remaining"] == expected_remaining

    # 5th wrong attempt -> 429 locked, with a locked_until.
    locked = _prove(request_id, WRONG_CODE)
    assert locked.status_code == 429, locked.text
    assert locked.json()["detail"]["error"] == "recovery_locked"
    assert locked.json()["detail"]["locked_until"]
    assert locked.json()["detail"]["attempts_remaining"] == 0

    # Prove while locked -> 429 and does NOT consume an attempt.
    again = _prove(request_id, WRONG_CODE)
    assert again.status_code == 429
    assert again.json()["detail"]["error"] == "recovery_locked"
    status = _status(request_id)
    assert status.status_code == 200, status.text
    assert status.json()["failed_attempts"] == 5
    assert status.json()["locked_until"]


# --- 4. burnt code reuse -----------------------------------------------------


def test_burnt_code_cannot_be_reused(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    code = body["recovery_codes"][0]

    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    proved = _prove(request_id, code)
    assert proved.status_code == 200, proved.text
    assert proved.json()["status"] == "pending_delay"

    # The proved request is pending_delay (non-terminal), so a fresh
    # request needs the open one cancelled first; cancelling with the
    # old key burns nothing, so the code stays burnt from the prove.
    cancelled = _cancel(request_id, headers={"X-MemoryBridge-Key": body["api_key"]})
    assert cancelled.status_code == 200, cancelled.text

    fresh = _start(slug, body["key_id"])
    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["recovery_request_id"] != request_id

    reuse = _prove(fresh.json()["recovery_request_id"], code)
    assert reuse.status_code == 401, reuse.text
    assert reuse.json()["detail"]["error"] == "invalid_recovery_code"
    assert reuse.json()["detail"]["attempts_remaining"] == 4


# --- 5. lock expiry resets the counter --------------------------------------


def test_lock_expiry_resets_attempt_counter(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    for _ in range(5):
        _prove(request_id, WRONG_CODE)
    status = _status(request_id)
    assert status.json()["failed_attempts"] == 5
    assert status.json()["locked_until"]

    # Move the lock into the past; the next wrong prove gets a fresh
    # set of attempts instead of re-locking immediately.
    _set_locked_until_past(request_id)
    resp = _prove(request_id, WRONG_CODE)
    assert resp.status_code == 401, resp.text
    assert resp.json()["detail"]["error"] == "invalid_recovery_code"
    assert resp.json()["detail"]["attempts_remaining"] == 4
    status = _status(request_id)
    assert status.json()["failed_attempts"] == 1
    assert status.json()["locked_until"] is None


# --- 6. cancel ---------------------------------------------------------------


def test_cancel_with_old_api_key_then_complete_is_409(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]
    # Prove first so the request is pending_delay (cancel works there too).
    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text

    cancelled = _cancel(request_id, headers={"X-MemoryBridge-Key": body["api_key"]})
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"

    # Complete after cancel -> 409 (terminal request).
    done = _complete(request_id)
    assert done.status_code == 409, done.text
    assert done.json()["detail"]["error"] == "recovery_wrong_state"


def test_cancel_with_recovery_code_burns_it(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    cancel_code = body["recovery_codes"][1]

    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    cancelled = _cancel(request_id, code=cancel_code)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"

    # The cancelling code is burned: the stored row has used_at set,
    # and proving with it on a fresh request -> 401.
    with _db() as db:
        row = (
            db.query(RecoveryCode)
            .filter(RecoveryCode.code_hash == hash_recovery_code(cancel_code))
            .one()
        )
        assert row.used_at is not None

    fresh = _start(slug, body["key_id"])
    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["recovery_request_id"] != request_id
    reuse = _prove(fresh.json()["recovery_request_id"], cancel_code)
    assert reuse.status_code == 401, reuse.text
    assert reuse.json()["detail"]["error"] == "invalid_recovery_code"


def test_cancel_without_auth_is_401(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    no_auth = _cancel(request_id)
    assert no_auth.status_code == 401, no_auth.text

    wrong_code = _cancel(request_id, code=WRONG_CODE)
    assert wrong_code.status_code == 401, wrong_code.text

    # Neither failed cancel changed the request: still awaiting_code.
    status = _status(request_id)
    assert status.json()["status"] == "awaiting_code"


# --- 7. complete: delay enforced, then re-issue ------------------------------


def test_complete_before_delay_409_then_reissues_new_key(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    old_codes = list(body["recovery_codes"])

    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]
    proved = _prove(request_id, old_codes[0])
    assert proved.status_code == 200, proved.text
    assert proved.json()["available_at"]

    # Complete before available_at -> 409 with available_at in the detail.
    early = _complete(request_id)
    assert early.status_code == 409, early.text
    assert early.json()["detail"]["error"] == "recovery_not_ready"
    assert early.json()["detail"]["available_at"] == proved.json()["available_at"]

    _set_available_at_past(request_id)
    done = _complete(request_id)
    assert done.status_code == 200, done.text
    new = done.json()
    assert new["tenant_id"] == body["tenant_id"]
    assert new["old_key_id"] == body["key_id"]
    assert new["key_id"] != body["key_id"]
    assert new["api_key"] != body["api_key"]
    assert new["api_key"].startswith("mbs_")
    uuid.UUID(new["key_id"])  # new key_id is a UUID
    assert len(new["recovery_codes"]) == 8
    assert len(set(new["recovery_codes"])) == 8
    for code in new["recovery_codes"]:
        assert CODE_RE.match(code), code
    # All 8 new codes differ from the old ones.
    assert not set(new["recovery_codes"]) & set(old_codes)

    # Old key is revoked: 401 on billing status; new key: 200.
    old_status = client.get(
        "/v1/billing/status",
        headers={"X-MemoryBridge-Key": body["api_key"]},
    )
    assert old_status.status_code == 401, old_status.text
    new_status = client.get(
        "/v1/billing/status",
        headers={"X-MemoryBridge-Key": new["api_key"]},
    )
    assert new_status.status_code == 200, new_status.text

    with _db() as db:
        old_key = (
            db.query(ServiceApiKey)
            .filter(ServiceApiKey.id == body["key_id"])
            .one()
        )
        assert old_key.status == "revoked"

    # Old unused recovery codes are superseded: proving with one on a
    # fresh request for the NEW key -> 401.
    fresh = _start(slug, new["key_id"])
    assert fresh.status_code == 201, fresh.text
    superseded = _prove(fresh.json()["recovery_request_id"], old_codes[1])
    assert superseded.status_code == 401, superseded.text
    assert superseded.json()["detail"]["error"] == "invalid_recovery_code"


# --- 8. memories untouched ---------------------------------------------------


def test_memories_survive_recovery_byte_exact(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    summary = "بازیابی کلید — byte-exact memory ✓ 12345"
    user_token, session_token = _store_memory(body["api_key"], summary)

    new = _recover_to_new_key(slug, body, code_index=2)

    # The same memory lists and recalls under the NEW key, byte-exact.
    new_headers = {"X-MemoryBridge-Key": new["api_key"]}
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=new_headers
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total_count"] == 1
    recalled = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=new_headers,
    )
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == summary
    assert recalled.json()["summary"].encode("utf-8") == summary.encode("utf-8")


# --- 9. audit trail ----------------------------------------------------------


def test_audit_trail_for_full_recovery_run(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    tenant_id = body["tenant_id"]

    start = _start(slug, body["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]

    failed = _prove(request_id, WRONG_CODE)
    assert failed.status_code == 401, failed.text
    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text
    _set_available_at_past(request_id)
    done = _complete(request_id)
    assert done.status_code == 200, done.text

    assert len(_audit_rows("key_recovery.start", "success", tenant_id)) >= 1
    assert len(_audit_rows("key_recovery.prove_ok", "success", tenant_id)) >= 1
    assert len(_audit_rows("key_recovery.complete", "success", tenant_id)) >= 1
    failed_rows = _audit_rows("key_recovery.prove_failed", "failure", tenant_id)
    assert len(failed_rows) == 1
    assert failed_rows[0].tenant_id == tenant_id
    assert failed_rows[0].resource_type == "key_recovery_request"
    assert failed_rows[0].resource_id == request_id
    # No code, key, or code hash anywhere in the audit rows.
    for row in failed_rows:
        blob = "|".join(
            str(v)
            for v in (
                row.actor_id,
                row.action,
                row.resource_type,
                row.resource_id,
                row.outcome,
            )
            if v is not None
        )
        assert body["recovery_codes"][0] not in blob
        assert body["api_key"] not in blob


# --- 10. new codes work ------------------------------------------------------


def test_new_codes_from_completed_recovery_work(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    new = _recover_to_new_key(slug, body, code_index=3)

    fresh = _start(slug, new["key_id"])
    assert fresh.status_code == 201, fresh.text
    assert fresh.json()["status"] == "awaiting_code"
    proved = _prove(fresh.json()["recovery_request_id"], new["recovery_codes"][0])
    assert proved.status_code == 200, proved.text
    assert proved.json()["status"] == "pending_delay"
    assert proved.json()["available_at"]
