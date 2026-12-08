"""PR-C tests: self-serve keys + audit read.

Covers POST /v1/auth/keys/rotate + /revoke, POST
/v1/key-recovery/emergency-revoke, GET /v1/audit/events, GET
/v1/admin/audit/events, and GET /v1/key-recovery/status through the
public API (tenants via POST /v1/billing/signup). Time travel (24h
delay, 15min lock) uses direct DB updates, as in
test_key_recovery.py; audit assertions flush the audit queue first
and every DB access opens a fresh session (see that module's
docstring for why).
"""

import re
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta

from app import audit as audit_module
from app.database import get_db, set_session_factory
from app.models import AuditEvent, KeyRecoveryRequest, RecoveryCode, ServiceApiKey, utc_now
from app.recovery_codes import hash_recovery_code
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

CODE_RE = re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}$")
WRONG_CODE = "ZZZZ-ZZZZ-ZZZZ-ZZZZ"
NOT_FOUND_BODY = {"detail": "Recovery request not found"}


# --- helpers ----------------------------------------------------------------


def _bind_conftest_db():
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


@contextmanager
def _db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


def _slug():
    return f"ss-{uuid.uuid4().hex[:12]}"


def _signup(slug):
    resp = client.post(
        "/v1/billing/signup",
        json={
            "company_name": f"SelfServe {slug}",
            "slug": slug,
            "email": f"{slug}@example.com",
            "plan_code": "free",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _headers(api_key):
    return {"X-MemoryBridge-Key": api_key}


def _billing_status(api_key):
    return client.get("/v1/billing/status", headers=_headers(api_key))


def _rotate(api_key):
    return client.post("/v1/auth/keys/rotate", headers=_headers(api_key))


def _revoke(api_key):
    return client.post("/v1/auth/keys/revoke", headers=_headers(api_key))


def _emergency(slug, key_id, code):
    return client.post(
        "/v1/key-recovery/emergency-revoke",
        json={"slug": slug, "key_id": key_id, "recovery_code": code},
    )


def _start(slug, key_id):
    return client.post("/v1/key-recovery/start", json={"slug": slug, "key_id": key_id})


def _prove(request_id, code):
    return client.post(f"/v1/key-recovery/{request_id}/prove", json={"code": code})


def _complete(request_id):
    return client.post(f"/v1/key-recovery/{request_id}/complete")


def _owner_status(api_key, slug, key_id):
    return client.get(
        "/v1/key-recovery/status",
        params={"slug": slug, "key_id": key_id},
        headers=_headers(api_key),
    )


def _audit_events(api_key, **params):
    assert audit_module.flush_audit(timeout=5) is True
    return client.get("/v1/audit/events", params=params, headers=_headers(api_key))


def _store_memory(api_key, summary):
    headers = _headers(api_key)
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


def _recall(api_key, user_token, session_token):
    return client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=_headers(api_key),
    )


def _set_available_at_past(request_id):
    with _db() as db:
        req = db.query(KeyRecoveryRequest).filter(KeyRecoveryRequest.id == request_id).one()
        req.available_at = utc_now() - timedelta(hours=1)
        db.commit()


def _set_locked_until_past(request_id):
    with _db() as db:
        req = db.query(KeyRecoveryRequest).filter(KeyRecoveryRequest.id == request_id).one()
        req.locked_until = utc_now() - timedelta(minutes=1)
        db.commit()


def _audit_rows(action, tenant_id):
    assert audit_module.flush_audit(timeout=5) is True
    with _db() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.tenant_id == tenant_id)
            .all()
        )


def _parse_iso(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


# --- 1. rotate ----------------------------------------------------------------


def test_rotate_old_key_dies_new_key_works(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    user_token, session_token = _store_memory(body["api_key"], "rotate me")

    rotated = _rotate(body["api_key"])
    assert rotated.status_code == 200, rotated.text
    new = rotated.json()
    assert new["tenant_id"] == body["tenant_id"]
    assert new["key_id"] != body["key_id"]
    uuid.UUID(new["key_id"])
    assert new["api_key"].startswith("mbs_")
    assert new["api_key"] != body["api_key"]
    assert new["key_prefix"] == new["api_key"][:12]
    assert len(new["recovery_codes"]) == 8
    for code in new["recovery_codes"]:
        assert CODE_RE.match(code), code
    assert not set(new["recovery_codes"]) & set(body["recovery_codes"])

    # Old key dies immediately; new key works (store + recall).
    assert _billing_status(body["api_key"]).status_code == 401
    assert _billing_status(new["api_key"]).status_code == 200
    recalled = _recall(new["api_key"], user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "rotate me"
    _store_memory(new["api_key"], "after rotate")

    with _db() as db:
        old_key = db.query(ServiceApiKey).filter(ServiceApiKey.id == body["key_id"]).one()
        assert old_key.status == "revoked"
        assert old_key.revoked_at is not None
        new_key = db.query(ServiceApiKey).filter(ServiceApiKey.id == new["key_id"]).one()
        assert new_key.status == "active"
        assert new_key.key_hash_version == 2
        assert new_key.name == old_key.name

    rows = _audit_rows("auth.key_rotated", body["tenant_id"])
    assert len(rows) == 1
    assert rows[0].outcome == "success"
    assert rows[0].actor_type == "service_key"
    assert rows[0].resource_type == "service_api_key"
    assert rows[0].resource_id == new["key_id"]


def test_rotate_supersedes_old_codes_and_new_codes_work(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    new = _rotate(body["api_key"]).json()

    with _db() as db:
        old_rows = (
            db.query(RecoveryCode)
            .filter(RecoveryCode.api_key_id == body["key_id"])
            .all()
        )
        assert len(old_rows) == 8
        assert all(row.superseded_at is not None for row in old_rows)

    # Old code cannot prove for the new key; a fresh code can.
    start = _start(slug, new["key_id"])
    assert start.status_code == 201, start.text
    request_id = start.json()["recovery_request_id"]
    stale = _prove(request_id, body["recovery_codes"][0])
    assert stale.status_code == 401, stale.text
    fresh = _prove(request_id, new["recovery_codes"][0])
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["status"] == "pending_delay"


def test_rotate_cancels_pending_recovery(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    request_id = start.json()["recovery_request_id"]
    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text

    rotated = _rotate(body["api_key"])
    assert rotated.status_code == 200, rotated.text

    status = _owner_status(rotated.json()["api_key"], slug, rotated.json()["key_id"])
    assert status.status_code == 200, status.text
    assert status.json()["recovery_pending"] is False

    done = _complete(request_id)
    assert done.status_code == 409, done.text
    assert done.json()["detail"]["error"] == "recovery_wrong_state"
    assert len(_audit_rows("key_recovery.cancel", body["tenant_id"])) == 1


# --- 2. revoke ----------------------------------------------------------------


def test_revoke_key_dies_immediately_and_recovery_still_works(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    user_token, session_token = _store_memory(body["api_key"], "revoke me")

    revoked = _revoke(body["api_key"])
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["key_id"] == body["key_id"]
    assert revoked.json()["status"] == "revoked"
    request_id = revoked.json()["recovery_request_id"]
    assert request_id

    assert _billing_status(body["api_key"]).status_code == 401
    # Second revoke with the dead key fails authentication.
    assert _revoke(body["api_key"]).status_code == 401

    rows = _audit_rows("auth.key_revoked", body["tenant_id"])
    assert len(rows) == 1
    assert rows[0].resource_id == body["key_id"]

    # The returned recovery request is the way back: prove -> 24h -> complete.
    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text
    assert proved.json()["status"] == "pending_delay"
    _set_available_at_past(request_id)
    done = _complete(request_id)
    assert done.status_code == 200, done.text
    recalled = _recall(done.json()["api_key"], user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "revoke me"


def test_env_key_rotate_and_revoke_are_403(api_client):
    _bind_conftest_db()
    rotated = client.post("/v1/auth/keys/rotate", headers=SERVICE_HEADERS)
    assert rotated.status_code == 403, rotated.text
    assert "operator" in rotated.json()["detail"]
    revoked = client.post("/v1/auth/keys/revoke", headers=SERVICE_HEADERS)
    assert revoked.status_code == 403, revoked.text
    assert "operator" in revoked.json()["detail"]
    # The env key itself still works afterwards.
    assert client.get("/v1/billing/status", headers=SERVICE_HEADERS).status_code == 200


# --- 3. emergency revoke --------------------------------------------------------


def test_emergency_revoke_valid_code_revokes_instantly_then_recovery_completes(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    user_token, session_token = _store_memory(body["api_key"], "emergency")
    code = body["recovery_codes"][0]

    resp = _emergency(slug, body["key_id"], code)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["revoked"] is True
    assert result["key_id"] == body["key_id"]
    assert result["status"] == "pending_delay"
    assert result["recovery_request_id"]
    completes_at = _parse_iso(result["completes_at"])
    assert timedelta(hours=23) < (completes_at - utc_now()) <= timedelta(hours=24, minutes=1)

    # Key is dead NOW, with no 24-hour wait.
    assert _billing_status(body["api_key"]).status_code == 401
    with _db() as db:
        key = db.query(ServiceApiKey).filter(ServiceApiKey.id == body["key_id"]).one()
        assert key.status == "revoked"
        code_row = (
            db.query(RecoveryCode)
            .filter(RecoveryCode.code_hash == hash_recovery_code(code))
            .one()
        )
        assert code_row.used_at is not None  # burned

    rows = _audit_rows("auth.key_emergency_revoked", body["tenant_id"])
    assert len(rows) == 1
    assert rows[0].actor_type == "key_recovery"
    assert rows[0].resource_type == "service_api_key"
    assert rows[0].resource_id == body["key_id"]

    # The burned code cannot be reused.
    reuse = _emergency(slug, body["key_id"], code)
    assert reuse.status_code == 404, reuse.text
    assert reuse.json() == NOT_FOUND_BODY

    # Replacement key still waits the full delay...
    early = _complete(result["recovery_request_id"])
    assert early.status_code == 409, early.text
    assert early.json()["detail"]["error"] == "recovery_not_ready"
    # ...and the existing recovery flow issues it afterwards.
    _set_available_at_past(result["recovery_request_id"])
    done = _complete(result["recovery_request_id"])
    assert done.status_code == 200, done.text
    assert done.json()["old_key_id"] == body["key_id"]
    recalled = _recall(done.json()["api_key"], user_token, session_token)
    assert recalled.status_code == 200, recalled.text
    assert recalled.json()["summary"] == "emergency"


def test_emergency_revoke_wrong_code_404_identical_to_unknown(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)

    wrong_code = _emergency(slug, body["key_id"], WRONG_CODE)
    unknown_slug = _emergency("no-such-tenant", body["key_id"], body["recovery_codes"][0])
    unknown_key = _emergency(slug, str(uuid.uuid4()), body["recovery_codes"][0])
    for resp in (wrong_code, unknown_slug, unknown_key):
        assert resp.status_code == 404, resp.text
        assert resp.json() == NOT_FOUND_BODY

    # The wrong code did not revoke anything, and the real code was not burned.
    assert _billing_status(body["api_key"]).status_code == 200
    ok = _emergency(slug, body["key_id"], body["recovery_codes"][0])
    assert ok.status_code == 200, ok.text


def test_emergency_revoke_locks_after_five_wrong_codes(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)

    for _ in range(4):
        resp = _emergency(slug, body["key_id"], WRONG_CODE)
        assert resp.status_code == 404, resp.text
        assert resp.json() == NOT_FOUND_BODY

    locked = _emergency(slug, body["key_id"], WRONG_CODE)
    assert locked.status_code == 429, locked.text
    assert locked.json()["detail"]["error"] == "recovery_locked"
    assert locked.json()["detail"]["locked_until"]
    assert locked.json()["detail"]["attempts_remaining"] == 0

    # Even the correct code is refused while locked.
    refused = _emergency(slug, body["key_id"], body["recovery_codes"][0])
    assert refused.status_code == 429, refused.text
    assert _billing_status(body["api_key"]).status_code == 200

    # After the lock expires the correct code works.
    with _db() as db:
        req = (
            db.query(KeyRecoveryRequest)
            .filter(KeyRecoveryRequest.api_key_id == body["key_id"])
            .one()
        )
        assert req.failed_attempts == 5
        request_id = req.id
    _set_locked_until_past(request_id)
    ok = _emergency(slug, body["key_id"], body["recovery_codes"][0])
    assert ok.status_code == 200, ok.text
    assert _billing_status(body["api_key"]).status_code == 401


def test_emergency_revoke_keeps_existing_delay(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    start = _start(slug, body["key_id"])
    request_id = start.json()["recovery_request_id"]
    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text
    original_available_at = proved.json()["available_at"]

    resp = _emergency(slug, body["key_id"], body["recovery_codes"][1])
    assert resp.status_code == 200, resp.text
    assert resp.json()["recovery_request_id"] == request_id
    # The 24h clock from the earlier prove is not restarted.
    assert resp.json()["completes_at"] == original_available_at
    assert _billing_status(body["api_key"]).status_code == 401


# --- 4. tenant audit read --------------------------------------------------------


def test_audit_read_tenant_isolation_and_shape(api_client):
    _bind_conftest_db()
    slug_a, slug_b = _slug(), _slug()
    a = _signup(slug_a)
    b = _signup(slug_b)
    _store_memory(a["api_key"], "tenant a")
    _store_memory(b["api_key"], "tenant b")

    resp = _audit_events(a["api_key"])
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["total_count"] >= 3
    assert payload["events"]
    for event in payload["events"]:
        assert event["tenant_id"] == a["tenant_id"]
        assert set(event) == {
            "id",
            "tenant_id",
            "action",
            "outcome",
            "actor_type",
            "actor_id",
            "resource_type",
            "resource_id",
            "created_at",
        }
    actions = {event["action"] for event in payload["events"]}
    assert "billing.signup" in actions
    assert "memory.store" in actions

    # Newest first.
    stamps = [event["created_at"] for event in payload["events"]]
    assert stamps == sorted(stamps, reverse=True)

    # Tenant B's trail is invisible to A even when filtering on B's actions.
    filtered = _audit_events(a["api_key"], action="memory.store")
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total_count"] == 1
    assert filtered.json()["events"][0]["tenant_id"] == a["tenant_id"]


def test_audit_read_pagination_and_filters(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)
    _store_memory(body["api_key"], "one")
    _store_memory(body["api_key"], "two")

    page1 = _audit_events(body["api_key"], limit=2, offset=0)
    assert page1.status_code == 200, page1.text
    total = page1.json()["total_count"]
    assert total > 2
    assert len(page1.json()["events"]) == 2
    page2 = _audit_events(body["api_key"], limit=2, offset=2)
    assert len(page2.json()["events"]) == 2
    ids1 = {e["id"] for e in page1.json()["events"]}
    ids2 = {e["id"] for e in page2.json()["events"]}
    assert not ids1 & ids2
    beyond = _audit_events(body["api_key"], limit=2, offset=total + 10)
    assert beyond.json()["events"] == []
    assert beyond.json()["total_count"] == total

    # Pagination bounds are enforced.
    assert _audit_events(body["api_key"], limit=201).status_code == 422
    assert _audit_events(body["api_key"], limit=0).status_code == 422
    assert _audit_events(body["api_key"], offset=-1).status_code == 422

    # Action filter.
    stores = _audit_events(body["api_key"], action="memory.store")
    assert stores.json()["total_count"] == 2
    assert all(e["action"] == "memory.store" for e in stores.json()["events"])
    none = _audit_events(body["api_key"], action="no.such.action")
    assert none.json()["total_count"] == 0

    # Time filters (inclusive ISO-8601 UTC).
    past = (utc_now() - timedelta(days=1)).isoformat() + "Z"
    future = (utc_now() + timedelta(days=1)).isoformat() + "Z"
    assert _audit_events(body["api_key"], since=past).json()["total_count"] == total
    assert _audit_events(body["api_key"], since=future).json()["total_count"] == 0
    assert _audit_events(body["api_key"], until=past).json()["total_count"] == 0
    assert _audit_events(body["api_key"], until=future).json()["total_count"] == total
    assert _audit_events(body["api_key"], since="not-a-date").status_code == 422
    assert _audit_events(body["api_key"], until="2026-13-99T99:99:99Z").status_code == 422


def test_audit_read_requires_auth(api_client):
    _bind_conftest_db()
    assert client.get("/v1/audit/events").status_code == 401
    bad = client.get("/v1/audit/events", headers=_headers("mbs_not_a_real_key_123456"))
    assert bad.status_code == 401


# --- 5. admin audit read ----------------------------------------------------------


def test_admin_audit_read_requires_admin_key_and_filters(api_client):
    _bind_conftest_db()
    slug_a, slug_b = _slug(), _slug()
    a = _signup(slug_a)
    b = _signup(slug_b)
    _store_memory(a["api_key"], "admin view")
    assert audit_module.flush_audit(timeout=5) is True

    assert client.get("/v1/admin/audit/events").status_code == 401
    wrong = client.get(
        "/v1/admin/audit/events",
        headers={"X-MemoryBridge-Admin-Key": "mba_wrong_admin_key_1234567890"},
    )
    assert wrong.status_code == 401
    # A service key is not an admin key.
    service = client.get("/v1/admin/audit/events", headers=_headers(a["api_key"]))
    assert service.status_code == 401

    all_events = client.get("/v1/admin/audit/events", headers=ADMIN_HEADERS)
    assert all_events.status_code == 200, all_events.text
    tenants_seen = {e["tenant_id"] for e in all_events.json()["events"]}
    assert {a["tenant_id"], b["tenant_id"]} <= tenants_seen

    only_a = client.get(
        "/v1/admin/audit/events",
        params={"tenant_id": a["tenant_id"]},
        headers=ADMIN_HEADERS,
    )
    assert only_a.status_code == 200, only_a.text
    assert only_a.json()["total_count"] >= 3
    assert all(e["tenant_id"] == a["tenant_id"] for e in only_a.json()["events"])

    unknown = client.get(
        "/v1/admin/audit/events",
        params={"tenant_id": str(uuid.uuid4())},
        headers=ADMIN_HEADERS,
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json()["total_count"] == 0

    bounded = client.get(
        "/v1/admin/audit/events", params={"limit": 201}, headers=ADMIN_HEADERS
    )
    assert bounded.status_code == 422
    by_action = client.get(
        "/v1/admin/audit/events",
        params={"tenant_id": a["tenant_id"], "action": "memory.store"},
        headers=ADMIN_HEADERS,
    )
    assert by_action.json()["total_count"] == 1


# --- 6. owner recovery status ------------------------------------------------------


def test_recovery_status_owner_view(api_client):
    _bind_conftest_db()
    slug = _slug()
    body = _signup(slug)

    none_pending = _owner_status(body["api_key"], slug, body["key_id"])
    assert none_pending.status_code == 200, none_pending.text
    assert none_pending.json()["recovery_pending"] is False
    assert none_pending.json()["status"] is None
    assert none_pending.json()["completes_at"] is None

    start = _start(slug, body["key_id"])
    request_id = start.json()["recovery_request_id"]
    awaiting = _owner_status(body["api_key"], slug, body["key_id"])
    assert awaiting.json()["recovery_pending"] is True
    assert awaiting.json()["status"] == "awaiting_code"
    assert awaiting.json()["recovery_request_id"] == request_id
    assert awaiting.json()["requested_at"]
    assert awaiting.json()["completes_at"] is None

    proved = _prove(request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text
    pending = _owner_status(body["api_key"], slug, body["key_id"])
    assert pending.status_code == 200, pending.text
    payload = pending.json()
    assert payload["recovery_pending"] is True
    assert payload["status"] == "pending_delay"
    assert payload["completes_at"] == proved.json()["available_at"]
    completes_at = _parse_iso(payload["completes_at"])
    assert timedelta(hours=23) < (completes_at - utc_now()) <= timedelta(hours=24, minutes=1)


def test_recovery_status_mismatch_is_404(api_client):
    _bind_conftest_db()
    slug_a, slug_b = _slug(), _slug()
    a = _signup(slug_a)
    b = _signup(slug_b)
    _start(slug_a, a["key_id"])

    wrong_key = _owner_status(a["api_key"], slug_a, str(uuid.uuid4()))
    assert wrong_key.status_code == 404, wrong_key.text
    wrong_slug = _owner_status(a["api_key"], slug_b, a["key_id"])
    assert wrong_slug.status_code == 404, wrong_slug.text
    # Another tenant's key cannot inspect A's recovery.
    foreign = _owner_status(b["api_key"], slug_a, a["key_id"])
    assert foreign.status_code == 404, foreign.text
    # Env keys own no recovery.
    env = client.get(
        "/v1/key-recovery/status",
        params={"slug": slug_a, "key_id": a["key_id"]},
        headers=SERVICE_HEADERS,
    )
    assert env.status_code == 404, env.text
    # No key at all -> 401.
    anon = client.get(
        "/v1/key-recovery/status", params={"slug": slug_a, "key_id": a["key_id"]}
    )
    assert anon.status_code == 401, anon.text


# --- marketplace channel guard (coordinator review) --------------------------


def test_rapidapi_channel_cannot_rotate_or_revoke_internal_key(api_client, monkeypatch):
    """A marketplace subscriber must never rotate/revoke the internal key.

    Rotation would disclose the internal mbs_ key in the response
    (bypassing marketplace billing via the direct key path); revoking
    it would lock the tenant out permanently. Both must 403, and the
    channel must keep working afterwards.
    """
    from app.config import clear_settings_cache

    monkeypatch.setenv("RAPIDAPI_PROXY_SECRET", "test-proxy-secret-0123456789")
    clear_settings_cache()
    try:
        headers = {
            "X-RapidAPI-Proxy-Secret": "test-proxy-secret-0123456789",
            "X-RapidAPI-User": "marketplace-bob",
            "X-RapidAPI-Subscription": "PRO",
        }
        # Provision the tenant through the channel.
        resp = api_client.post(
            "/v1/memory/store",
            json={"user_token": "bob-user-0123456789abcdef0", "summary": "hi"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text

        for path in ("/v1/auth/keys/rotate", "/v1/auth/keys/revoke"):
            resp = api_client.post(path, headers=headers)
            assert resp.status_code == 403, (path, resp.text)
            assert "mbs_" not in resp.text

        # The channel still works: the internal key was untouched.
        resp = api_client.post(
            "/v1/memory/store",
            json={"user_token": "bob-user-0123456789abcdef0", "summary": "again"},
            headers=headers,
        )
        assert resp.status_code == 201, resp.text
    finally:
        clear_settings_cache()
