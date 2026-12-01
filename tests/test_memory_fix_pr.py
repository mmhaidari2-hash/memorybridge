"""Regression tests for the MemoryBridge FIX PR (piece 2: backend core).

Covers the three items owned by this piece, after hard-test round 2
(1 Dec 2026):

- P0b: read paths (recall/list/update/delete) return 404 for an unknown
  OR foreign user token — identically — and never create a user row.
  ``store`` keeps auto-create. The regression scenario is the post-S1
  world: NO globally-unique index on users.user_token_hash (the admin
  dropped it), so the old ``get_user`` upsert silently created a shadow
  user under the caller tenant and ``list`` returned 200-empty. These
  tests deliberately do NOT re-add that index.
- Q7: store idempotency via the ``Idempotency-Key`` header.
- F1a (memory half): failed memory outcomes write an audit row with
  outcome ``not_found`` — never carrying a token or a summary.

Audit assertions use ``flush_audit`` (see test_pool_audit_hardening):
the audit worker writes asynchronously, so rows are only asserted
after the queue has drained.
"""

import hashlib
import threading

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app import audit as audit_module
from app.billing import ensure_plans
from app.bootstrap import ensure_default_tenant
from app.database import Base, get_db, set_session_factory
from app.models import AuditEvent, MemoryRecord, Tenant, User
from app.rate_limit import rate_limiter
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)

GENERIC_NOT_FOUND = "Memory session not found"
UNKNOWN_TOKEN = "mb_unknown_user_token_1234567890"
NONEXISTENT_TOKEN = "mb_nonexistent_token_0987654321"
UNKNOWN_SESSION = "sess_unknown_session_token_1234"


# --- helpers ----------------------------------------------------------------


def _make_tenant_with_memory(slug, n_memories=1):
    """Create a tenant + key, a user token, and stored memories under it.

    Returns (tenant_headers, user_token, [session_token, ...]).
    """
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
    headers = {"X-MemoryBridge-Key": key.json()["api_key"]}

    user_token = client.post(
        "/v1/auth/token",
        json={"full_name": "Tenant User"},
        headers=headers,
    ).json()["user_token"]

    sessions = []
    for i in range(n_memories):
        store = client.post(
            "/v1/memory/store",
            json={
                "user_token": user_token,
                "summary": f"tenant secret {i}",
                "stage": "onboarding",
            },
            headers=headers,
        )
        assert store.status_code == 201, store.text
        sessions.append(store.json()["session_token"])
    return headers, user_token, sessions


def _new_user_token(headers=SERVICE_HEADERS):
    """A user token that owns a user row but no memories yet."""
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _default_tenant_id():
    with TestingSessionLocal() as db:
        tenant = db.query(Tenant).filter(Tenant.slug == "default").first()
        assert tenant is not None, "default tenant must exist after a request"
        return tenant.id


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same quirk as test_pool_audit_hardening._bind_conftest_db: other
    test modules rebind the shared session factory to their own engines
    at import/reset time, and conftest's ``api_client`` fixture does not
    rebind it — so without this, the background audit worker would write
    into whichever module's database was bound last and this file's
    audit assertions (which query conftest's engine) would see nothing.
    Draining the queue first lets any item queued by an earlier test land
    in that test's own database instead of this one.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _audit_rows(action, outcome):
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == action, AuditEvent.outcome == outcome)
            .all()
        )


def _assert_no_secret_leak(rows, *secrets):
    for row in rows:
        blob = "|".join(
            str(v) for v in (
                row.tenant_id,
                row.actor_type,
                row.actor_id,
                row.action,
                row.resource_type,
                row.resource_id,
                row.outcome,
                row.request_id,
            )
            if v is not None
        )
        for secret in secrets:
            assert secret not in blob, f"secret leaked into audit row: {secret!r}"


# --- P0b: the 404 contract on read paths ------------------------------------


def test_list_unknown_token_returns_404_and_creates_no_user(api_client):
    response = client.post(
        "/v1/memory/list", json={"user_token": UNKNOWN_TOKEN}, headers=SERVICE_HEADERS
    )
    assert response.status_code == 404
    assert response.json()["detail"] == GENERIC_NOT_FOUND
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 0


def test_list_foreign_and_nonexistent_are_identical(api_client):
    owner_headers, foreign_token, _ = _make_tenant_with_memory("p0b-victim", n_memories=2)

    foreign = client.post(
        "/v1/memory/list", json={"user_token": foreign_token}, headers=SERVICE_HEADERS
    )
    nonexistent = client.post(
        "/v1/memory/list", json={"user_token": NONEXISTENT_TOKEN}, headers=SERVICE_HEADERS
    )

    assert foreign.status_code == 404 == nonexistent.status_code
    assert foreign.json() == nonexistent.json()
    assert foreign.json()["detail"] == GENERIC_NOT_FOUND
    assert "tenant secret" not in foreign.text
    # No shadow user under the caller tenant: only the victim's user exists.
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1


def test_recall_update_delete_foreign_and_nonexistent_are_identical(api_client):
    owner_headers, foreign_token, (session_token,) = _make_tenant_with_memory("p0b-victim2")

    cases = [
        (
            "recall",
            lambda token: client.post(
                "/v1/memory/recall",
                json={"user_token": token, "session_token": session_token},
                headers=SERVICE_HEADERS,
            ),
        ),
        (
            "update",
            lambda token: client.put(
                "/v1/memory/update",
                json={
                    "user_token": token,
                    "session_token": session_token,
                    "summary": "attacker overwrite",
                    "stage": "active",
                },
                headers=SERVICE_HEADERS,
            ),
        ),
        (
            "delete",
            lambda token: client.post(
                "/v1/memory/delete",
                json={"user_token": token, "session_token": session_token},
                headers=SERVICE_HEADERS,
            ),
        ),
    ]
    for name, call in cases:
        foreign = call(foreign_token)
        nonexistent = call(NONEXISTENT_TOKEN)
        assert foreign.status_code == 404 == nonexistent.status_code, name
        assert foreign.json() == nonexistent.json(), name
        assert foreign.json()["detail"] == GENERIC_NOT_FOUND, name
        assert "tenant secret" not in foreign.text, name
        assert "attacker overwrite" not in foreign.text, name

    # The victim's memory is untouched by all three attempts.
    still_there = client.post(
        "/v1/memory/recall",
        json={"user_token": foreign_token, "session_token": session_token},
        headers=owner_headers,
    )
    assert still_there.status_code == 200
    assert still_there.json()["summary"] == "tenant secret 0"
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 1


def test_store_foreign_and_nonexistent_both_201(api_client):
    """Store KEEPS auto-create: foreign and nonexistent tokens both 201,
    each under the caller tenant, and identically."""
    owner_headers, foreign_token, _ = _make_tenant_with_memory("p0b-store")

    foreign = client.post(
        "/v1/memory/store",
        json={"user_token": foreign_token, "summary": "caller copy"},
        headers=SERVICE_HEADERS,
    )
    nonexistent = client.post(
        "/v1/memory/store",
        json={"user_token": NONEXISTENT_TOKEN, "summary": "caller copy"},
        headers=SERVICE_HEADERS,
    )
    assert foreign.status_code == 201
    assert nonexistent.status_code == 201
    assert foreign.json()["session_token"] != nonexistent.json()["session_token"]
    with TestingSessionLocal() as db:
        # victim user + two caller-tenant users.
        assert db.query(User).count() == 3
        assert db.query(MemoryRecord).count() == 3


def test_own_token_zero_memories_list_is_200_empty(api_client):
    user_token = _new_user_token()
    response = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=SERVICE_HEADERS
    )
    assert response.status_code == 200
    assert response.json()["total_count"] == 0
    assert response.json()["sessions"] == []


def test_read_paths_do_not_create_user_row(api_client):
    with TestingSessionLocal() as db:
        assert db.query(User).count() == 0

    for call in (
        lambda: client.post(
            "/v1/memory/list", json={"user_token": UNKNOWN_TOKEN}, headers=SERVICE_HEADERS
        ),
        lambda: client.post(
            "/v1/memory/recall",
            json={"user_token": UNKNOWN_TOKEN, "session_token": UNKNOWN_SESSION},
            headers=SERVICE_HEADERS,
        ),
        lambda: client.put(
            "/v1/memory/update",
            json={
                "user_token": UNKNOWN_TOKEN,
                "session_token": UNKNOWN_SESSION,
                "summary": "x",
            },
            headers=SERVICE_HEADERS,
        ),
        lambda: client.post(
            "/v1/memory/delete",
            json={"user_token": UNKNOWN_TOKEN, "session_token": UNKNOWN_SESSION},
            headers=SERVICE_HEADERS,
        ),
    ):
        assert call().status_code == 404

    with TestingSessionLocal() as db:
        assert db.query(User).count() == 0


# --- Q7: store idempotency ---------------------------------------------------


def _store(payload, key=None, headers=SERVICE_HEADERS):
    extra = {"Idempotency-Key": key} if key else {}
    return client.post(
        "/v1/memory/store", json=payload, headers={**headers, **extra}
    )


def test_store_idempotency_same_key_same_payload_returns_original(api_client):
    user_token = _new_user_token()
    payload = {"user_token": user_token, "summary": "idem original", "stage": "onboarding"}

    first = _store(payload, key="idem-key-001")
    assert first.status_code == 201, first.text
    second = _store(payload, key="idem-key-001")
    assert second.status_code == 201, second.text

    # The ORIGINAL session: same token, no duplicate row.
    assert second.json()["session_token"] == first.json()["session_token"]
    assert second.json()["summary"] == "idem original"
    assert second.json()["stage"] == "onboarding"
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1
        record = db.query(MemoryRecord).first()
        # Only hashes are stored — never the raw key or the plaintext.
        assert record.idempotency_key_hash == hashlib.sha256(b"idem-key-001").hexdigest()
        assert record.idempotency_key_hash != "idem-key-001"
        assert record.idempotency_fingerprint == hashlib.sha256(
            b"onboarding\x00idem original"
        ).hexdigest()
        assert record.idempotency_fingerprint != "idem original"


def test_store_idempotency_same_key_explicit_session_token(api_client):
    user_token = _new_user_token()
    payload = {
        "user_token": user_token,
        "session_token": "sess_explicit_idem_token_0001",
        "summary": "explicit token",
    }
    first = _store(payload, key="idem-key-002")
    second = _store(payload, key="idem-key-002")
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["session_token"] == "sess_explicit_idem_token_0001"
    assert second.json()["session_token"] == first.json()["session_token"]
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1


def test_store_idempotency_same_key_different_summary_is_409(api_client):
    user_token = _new_user_token()
    first = _store(
        {"user_token": user_token, "summary": "original summary"},
        key="idem-key-003",
    )
    assert first.status_code == 201
    second = _store(
        {"user_token": user_token, "summary": "a different summary"},
        key="idem-key-003",
    )
    assert second.status_code == 409
    assert second.json()["detail"] == "Idempotency key reused with a different payload"
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1
    # The original is intact.
    recall = client.post(
        "/v1/memory/recall",
        json={
            "user_token": user_token,
            "session_token": first.json()["session_token"],
        },
        headers=SERVICE_HEADERS,
    )
    assert recall.status_code == 200
    assert recall.json()["summary"] == "original summary"


def test_store_idempotency_same_key_different_stage_is_409(api_client):
    user_token = _new_user_token()
    payload = {"user_token": user_token, "summary": "same words", "stage": "onboarding"}
    assert _store(payload, key="idem-key-004").status_code == 201
    changed = _store(
        {"user_token": user_token, "summary": "same words", "stage": "active"},
        key="idem-key-004",
    )
    assert changed.status_code == 409
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1


def test_store_idempotency_same_key_different_session_token_is_409(api_client):
    user_token = _new_user_token()
    assert (
        _store(
            {
                "user_token": user_token,
                "session_token": "sess_idem_token_alpha_0001",
                "summary": "same words",
            },
            key="idem-key-005",
        ).status_code
        == 201
    )
    changed = _store(
        {
            "user_token": user_token,
            "session_token": "sess_idem_token_beta_0002",
            "summary": "same words",
        },
        key="idem-key-005",
    )
    assert changed.status_code == 409
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1


def test_store_idempotency_different_keys_store_two_rows(api_client):
    user_token = _new_user_token()
    payload = {"user_token": user_token, "summary": "twice, on purpose"}
    first = _store(payload, key="idem-key-006a")
    second = _store(payload, key="idem-key-006b")
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["session_token"] != second.json()["session_token"]
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 2


def test_store_without_key_still_duplicates(api_client):
    """Idempotency is opt-in: without the header, the old behaviour
    (a retry stores a second memory) is unchanged."""
    user_token = _new_user_token()
    payload = {"user_token": user_token, "summary": "no key at all"}
    first = _store(payload)
    second = _store(payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["session_token"] != second.json()["session_token"]
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 2


def test_store_idempotency_replay_does_not_burn_quota(api_client):
    user_token = _new_user_token()
    payload = {"user_token": user_token, "summary": "quota check"}
    assert _store(payload, key="idem-key-007").status_code == 201

    before = client.get("/v1/billing/status", headers=SERVICE_HEADERS)
    assert before.status_code == 200
    used_before = before.json()["ops_used"]

    replay = _store(payload, key="idem-key-007")
    assert replay.status_code == 201

    after = client.get("/v1/billing/status", headers=SERVICE_HEADERS)
    assert after.status_code == 200
    assert after.json()["ops_used"] == used_before


def test_store_idempotency_concurrent_duplicates_collapse_to_one_row(tmp_path):
    """10 threads, same key + same payload, at once: exactly one row,
    every response 201 with the SAME session_token.

    Setup mirrors test_billing_concurrent_usage (B1): each thread needs
    its own SQLite connection, so this uses a throwaway file DB with
    NullPool + WAL — the suite's shared in-memory StaticPool engine
    would serialize all threads onto one connection and the race could
    never fire.
    """
    db_path = tmp_path / "idem.sqlite3"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10},
        poolclass=NullPool,
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    prev_override = app.dependency_overrides.get(get_db)

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with session_factory() as db:
            ensure_plans(db)
            ensure_default_tenant(db)
        user_token = client.post(
            "/v1/auth/token", json={}, headers=SERVICE_HEADERS
        ).json()["user_token"]
        rate_limiter.reset()

        threads_n = 10
        barrier = threading.Barrier(threads_n, timeout=30)
        results = [None] * threads_n

        def _worker(idx):
            try:
                barrier.wait(timeout=30)
                local_client = TestClient(app, raise_server_exceptions=False)
                resp = local_client.post(
                    "/v1/memory/store",
                    json={
                        "user_token": user_token,
                        "summary": "concurrent idem",
                        "stage": "onboarding",
                    },
                    headers={**SERVICE_HEADERS, "Idempotency-Key": "idem-key-race-001"},
                )
                results[idx] = (resp.status_code, resp.json().get("session_token"))
            except Exception as exc:  # noqa: BLE001 - record thread failures
                results[idx] = (f"{type(exc).__name__}: {exc}", None)

        threads = [
            threading.Thread(target=_worker, args=(i,)) for i in range(threads_n)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not any(t.is_alive() for t in threads), "store thread hung"

        assert all(code == 201 for code, _ in results), f"all must be 201: {results}"
        tokens = {token for _, token in results}
        assert len(tokens) == 1, f"all threads must get the same token: {results}"
        with session_factory() as db:
            assert db.query(MemoryRecord).count() == 1
    finally:
        if prev_override is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev_override
        engine.dispose()


# --- F1a (memory half): failed outcomes are audited --------------------------


def test_failed_recall_audits_not_found(api_client):
    _bind_conftest_db()
    response = client.post(
        "/v1/memory/recall",
        json={"user_token": UNKNOWN_TOKEN, "session_token": UNKNOWN_SESSION},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 404

    rows = _audit_rows("memory.recall", "not_found")
    assert len(rows) == 1
    row = rows[0]
    assert row.tenant_id == _default_tenant_id()
    assert row.actor_type == "service_key"
    assert row.resource_type == "memory"
    assert row.resource_id is None
    _assert_no_secret_leak(rows, UNKNOWN_TOKEN, UNKNOWN_SESSION)


def test_failed_list_audits_not_found(api_client):
    _bind_conftest_db()
    response = client.post(
        "/v1/memory/list", json={"user_token": UNKNOWN_TOKEN}, headers=SERVICE_HEADERS
    )
    assert response.status_code == 404

    rows = _audit_rows("memory.list", "not_found")
    assert len(rows) == 1
    assert rows[0].tenant_id == _default_tenant_id()
    assert rows[0].actor_type == "service_key"
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, UNKNOWN_TOKEN)


def test_failed_update_and_delete_audit_not_found(api_client):
    _bind_conftest_db()
    assert (
        client.put(
            "/v1/memory/update",
            json={
                "user_token": UNKNOWN_TOKEN,
                "session_token": UNKNOWN_SESSION,
                "summary": "never lands",
            },
            headers=SERVICE_HEADERS,
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/v1/memory/delete",
            json={"user_token": UNKNOWN_TOKEN, "session_token": UNKNOWN_SESSION},
            headers=SERVICE_HEADERS,
        ).status_code
        == 404
    )

    update_rows = _audit_rows("memory.update", "not_found")
    assert len(update_rows) == 1
    assert update_rows[0].tenant_id == _default_tenant_id()
    assert update_rows[0].resource_id is None
    delete_rows = _audit_rows("memory.delete", "not_found")
    assert len(delete_rows) == 1
    assert delete_rows[0].tenant_id == _default_tenant_id()
    assert delete_rows[0].resource_id is None
    _assert_no_secret_leak(
        update_rows + delete_rows, UNKNOWN_TOKEN, UNKNOWN_SESSION, "never lands"
    )


def test_missing_session_audits_not_found(api_client):
    _bind_conftest_db()
    user_token = _new_user_token()
    response = client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": UNKNOWN_SESSION},
        headers=SERVICE_HEADERS,
    )
    assert response.status_code == 404

    rows = _audit_rows("memory.recall", "not_found")
    assert len(rows) == 1
    assert rows[0].tenant_id == _default_tenant_id()
    assert rows[0].resource_type == "memory"
    assert rows[0].resource_id is None
    _assert_no_secret_leak(rows, user_token, UNKNOWN_SESSION)
