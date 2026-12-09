"""PR-F hardening slice: audit hash chain, stage filter, memory TTL,
HEAD support, and the self-migrating entrypoint.

Chain semantics pinned here (app/audit.py): per-scope (tenant_id, or
"__system__" for NULL-tenant rows) SHA-256 chain, genesis prev_hash
"0"*64, pre-0015 NULL-hash rows verify as an unverified legacy
prefix, and tampering / deletion / reordering fails verification at
the first broken row. TTL semantics: expired memories are
indistinguishable from missing ones on every path, and
purge_expired_once reclaims the rows (decrementing the 0014
memories_count counter when that column exists).
"""

import subprocess
import threading
from datetime import timedelta
from pathlib import Path

from sqlalchemy import create_engine, inspect, text

from app import audit as audit_module
from app.audit import (
    GENESIS_HASH,
    SYSTEM_SCOPE,
    compute_event_hash,
    format_chain_timestamp,
    verify_audit_chain,
)
from app.models import AuditEvent, MemoryRecord, Tenant, utc_now
from routers.memory import purge_expired_once
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIST = REPO_ROOT / "web" / "dist"


# --- helpers -----------------------------------------------------------------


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
        json={"name": "chain-test"},
        headers=ADMIN_HEADERS,
    )
    assert key.status_code == 201, key.text
    return {"X-MemoryBridge-Key": key.json()["api_key"]}, tenant_id


def _user_token(headers):
    resp = client.post("/v1/auth/token", json={}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["user_token"]


def _store(headers, user_token, summary="chain probe", **extra):
    payload = {"user_token": user_token, "summary": summary}
    payload.update(extra)
    resp = client.post("/v1/memory/store", json=payload, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp


def _recall(headers, user_token, session_token):
    return client.post(
        "/v1/memory/recall",
        json={"user_token": user_token, "session_token": session_token},
        headers=headers,
    )


def _chained_rows(db, tenant_id):
    return (
        db.query(AuditEvent)
        .filter(
            AuditEvent.tenant_id == tenant_id,
            AuditEvent.event_hash.isnot(None),
        )
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        .all()
    )


def _emit_events(headers, user_token, session_token, recalls):
    for _ in range(recalls):
        resp = _recall(headers, user_token, session_token)
        assert resp.status_code == 200, resp.text
    assert audit_module.flush_audit(timeout=10)


def _force_expire(session_token_hash_record_id):
    with TestingSessionLocal() as db:
        record = (
            db.query(MemoryRecord)
            .filter(MemoryRecord.id == session_token_hash_record_id)
            .one()
        )
        record.expires_at = utc_now() - timedelta(seconds=5)
        db.commit()


def _memory_id_for(headers, user_token, session_token):
    listed = client.post(
        "/v1/memory/list", json={"user_token": user_token}, headers=headers
    )
    assert listed.status_code == 200, listed.text
    with TestingSessionLocal() as db:
        from app.security import hash_token

        record = (
            db.query(MemoryRecord)
            .filter(
                MemoryRecord.session_token_hash == hash_token(session_token)
            )
            .one()
        )
        return record.id


# --- audit hash chain ----------------------------------------------------------


def test_chain_crosses_batch_boundary_and_verifies(api_client):
    headers, tenant_id = _make_tenant_key("chain-batch")
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    # 120 recalls + the store (and setup events) push the scope well
    # past one 100-row writer batch.
    _emit_events(headers, user, session, 120)

    with TestingSessionLocal() as db:
        rows = _chained_rows(db, tenant_id)
        assert len(rows) >= 121
        assert rows[0].prev_hash == GENESIS_HASH
        # Linkage holds across the batch boundary at row 100/101.
        assert rows[100].prev_hash == rows[99].event_hash
        assert all(row.event_hash and row.prev_hash for row in rows)
        stamps = [row.created_at for row in rows]
        assert stamps == sorted(stamps)
        assert len(set(stamps)) == len(stamps), "created_at must be unique per scope"
        ok, first_bad, checked = verify_audit_chain(db, tenant_id)
        assert ok is True and first_bad is None
        assert checked == len(rows)


def test_chain_threaded_burst_batches_and_verifies(api_client):
    _headers, tenant_id = _make_tenant_key("chain-burst")

    def emit(index):
        audit_module.record_audit(
            tenant_id=tenant_id,
            actor_type="service_key",
            actor_id="burst",
            action="test.burst",
            outcome="success",
            resource_type="memory",
            resource_id=f"burst-{index}",
            request_id=None,
        )

    threads = [threading.Thread(target=emit, args=(i,)) for i in range(130)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert audit_module.flush_audit(timeout=10)

    with TestingSessionLocal() as db:
        ok, first_bad, checked = verify_audit_chain(db, tenant_id)
        assert ok is True and first_bad is None
        assert checked >= 130


def test_chain_tampered_action_fails_at_that_row(api_client):
    headers, tenant_id = _make_tenant_key("chain-tamper")
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 3)

    with TestingSessionLocal() as db:
        rows = _chained_rows(db, tenant_id)
        victim = rows[1]
        db.execute(
            text("UPDATE audit_events SET action = 'memory.forged' WHERE id = :id"),
            {"id": victim.id},
        )
        db.commit()
        ok, first_bad, checked = verify_audit_chain(db, tenant_id)
        assert ok is False
        assert first_bad == victim.id
        assert checked == 1


def test_chain_deleted_middle_row_fails(api_client):
    headers, tenant_id = _make_tenant_key("chain-delete")
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 4)

    with TestingSessionLocal() as db:
        rows = _chained_rows(db, tenant_id)
        assert len(rows) >= 5
        middle, successor = rows[2], rows[3]
        db.execute(
            text("DELETE FROM audit_events WHERE id = :id"), {"id": middle.id}
        )
        db.commit()
        ok, first_bad, _checked = verify_audit_chain(db, tenant_id)
        assert ok is False
        assert first_bad == successor.id


def test_chain_reordered_rows_fail(api_client):
    headers, tenant_id = _make_tenant_key("chain-reorder")
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 3)

    with TestingSessionLocal() as db:
        rows = _chained_rows(db, tenant_id)
        second, third = rows[1], rows[2]
        # ISO strings, not datetime objects: portable across the
        # SQLite and Postgres drivers without adapter warnings.
        second_stamp = second.created_at.isoformat(sep=" ")
        third_stamp = third.created_at.isoformat(sep=" ")
        db.execute(
            text("UPDATE audit_events SET created_at = :ts WHERE id = :id"),
            {"ts": third_stamp, "id": second.id},
        )
        db.execute(
            text("UPDATE audit_events SET created_at = :ts WHERE id = :id"),
            {"ts": second_stamp, "id": third.id},
        )
        db.commit()
        ok, first_bad, _checked = verify_audit_chain(db, tenant_id)
        assert ok is False
        assert first_bad is not None


def test_chain_legacy_prefix_does_not_break_verification(api_client):
    headers, tenant_id = _make_tenant_key("chain-legacy")
    # Pre-0015 style rows: NULL hashes, timestamps before any chained
    # row. They must verify as a present-but-unverified prefix.
    base = utc_now() - timedelta(days=30)
    with TestingSessionLocal() as db:
        for i in range(3):
            db.add(
                AuditEvent(
                    tenant_id=tenant_id,
                    actor_type="service_key",
                    actor_id="legacy",
                    action="memory.store",
                    outcome="success",
                    resource_type="memory",
                    resource_id=f"legacy-{i}",
                    request_id=None,
                    prev_hash=None,
                    event_hash=None,
                    created_at=base + timedelta(microseconds=i),
                )
            )
        db.commit()

    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 2)

    with TestingSessionLocal() as db:
        chained = _chained_rows(db, tenant_id)
        assert chained and chained[0].prev_hash == GENESIS_HASH
        ok, first_bad, checked = verify_audit_chain(db, tenant_id)
        assert ok is True and first_bad is None
        assert checked == len(chained)
        legacy = (
            db.query(AuditEvent)
            .filter(
                AuditEvent.tenant_id == tenant_id,
                AuditEvent.event_hash.is_(None),
            )
            .count()
        )
        assert legacy == 3


def test_chain_system_scope_is_independent(api_client):
    # audit_events.tenant_id is NOT NULL with an FK, so NULL-tenant
    # rows cannot exist in the current schema; the "__system__" scope
    # is exercised through a literal "__system__" tenant, which the
    # scope mapping treats identically. The NULL mapping itself is
    # pinned by the helper assertions below.
    assert audit_module._audit_scope(None) == SYSTEM_SCOPE
    assert audit_module._audit_scope("") == SYSTEM_SCOPE
    assert audit_module._audit_scope("tenant-x") == "tenant-x"

    headers, tenant_id = _make_tenant_key("chain-scopes")
    with TestingSessionLocal() as db:
        db.add(
            Tenant(
                id=SYSTEM_SCOPE,
                name="System Scope",
                slug="system-scope-test",
                status="active",
            )
        )
        db.commit()

    for i in range(3):
        audit_module.record_audit(
            tenant_id=SYSTEM_SCOPE,
            actor_type="system",
            actor_id=None,
            action="system.probe",
            outcome="success",
            resource_type=None,
            resource_id=f"sys-{i}",
            request_id=None,
        )
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 2)

    with TestingSessionLocal() as db:
        sys_ok, sys_bad, sys_checked = verify_audit_chain(db, SYSTEM_SCOPE)
        assert sys_ok is True and sys_bad is None and sys_checked == 3
        ten_ok, ten_bad, ten_checked = verify_audit_chain(db, tenant_id)
        assert ten_ok is True and ten_bad is None and ten_checked >= 3

        # Tampering with the system chain must not disturb the tenant's.
        victim = _chained_rows(db, SYSTEM_SCOPE)[0]
        db.execute(
            text("UPDATE audit_events SET outcome = 'forged' WHERE id = :id"),
            {"id": victim.id},
        )
        db.commit()
        sys_ok, sys_bad, _ = verify_audit_chain(db, SYSTEM_SCOPE)
        assert sys_ok is False and sys_bad == victim.id
        ten_ok, ten_bad, _ = verify_audit_chain(db, tenant_id)
        assert ten_ok is True and ten_bad is None


def test_chain_survives_writer_restart(api_client):
    headers, tenant_id = _make_tenant_key("chain-restart")
    user = _user_token(headers)
    session = _store(headers, user).json()["session_token"]
    _emit_events(headers, user, session, 2)

    # Simulate a process restart: the worker (and its in-memory chain
    # state) goes away; the next write must continue from the DB head.
    assert audit_module.shutdown_audit(timeout=10)
    _emit_events(headers, user, session, 2)

    with TestingSessionLocal() as db:
        ok, first_bad, checked = verify_audit_chain(db, tenant_id)
        assert ok is True and first_bad is None
        assert checked >= 5


def test_chain_canonical_form_is_stable():
    stamp = utc_now().replace(microsecond=123456)
    assert format_chain_timestamp(stamp).endswith(".123456")
    kwargs = dict(
        prev_hash=GENESIS_HASH,
        scope="tenant-1",
        actor_type="service_key",
        actor_id=None,
        action="memory.store",
        outcome="success",
        resource_type="memory",
        resource_id="rec-1",
        request_id=None,
        created_at=stamp,
    )
    first = compute_event_hash(**kwargs)
    assert first == compute_event_hash(**kwargs)
    assert len(first) == 64
    changed = dict(kwargs, outcome="conflict")
    assert compute_event_hash(**changed) != first


# --- stage filter ----------------------------------------------------------------


def test_stage_filter_returns_only_matches(api_client):
    headers, _tenant_id = _make_tenant_key("stage-filter")
    user = _user_token(headers)
    _store(headers, user, "alpha memory", stage="alpha")
    _store(headers, user, "beta memory", stage="beta")
    _store(headers, user, "unstaged memory")

    def list_sessions(**extra):
        payload = {"user_token": user}
        payload.update(extra)
        resp = client.post("/v1/memory/list", json=payload, headers=headers)
        assert resp.status_code == 200, resp.text
        return resp.json()

    everything = list_sessions()
    assert everything["total_count"] == 3
    assert len(everything["sessions"]) == 3

    alpha = list_sessions(stage="alpha")
    assert alpha["total_count"] == 1
    assert [s["stage"] for s in alpha["sessions"]] == ["alpha"]

    beta = list_sessions(stage="beta")
    assert beta["total_count"] == 1
    assert [s["stage"] for s in beta["sessions"]] == ["beta"]

    # Stage is a free-form string (no enum on store), so an unknown
    # stage matches nothing instead of erroring.
    unknown = list_sessions(stage="no-such-stage")
    assert unknown["total_count"] == 0
    assert unknown["sessions"] == []

    # Store's validation mirrors: stage over 100 chars is a 422.
    too_long = client.post(
        "/v1/memory/list",
        json={"user_token": user, "stage": "x" * 101},
        headers=headers,
    )
    assert too_long.status_code == 422


# --- TTL -------------------------------------------------------------------------


def test_ttl_store_sets_expiry_and_recall_works(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-basic")
    user = _user_token(headers)
    stored = _store(headers, user, "ttl memory", ttl_seconds=3600)
    session = stored.json()["session_token"]

    with TestingSessionLocal() as db:
        from app.security import hash_token

        record = (
            db.query(MemoryRecord)
            .filter(MemoryRecord.session_token_hash == hash_token(session))
            .one()
        )
        assert record.expires_at is not None
        delta = record.expires_at - record.created_at
        assert delta == timedelta(seconds=3600)

    recalled = _recall(headers, user, session)
    assert recalled.status_code == 200
    assert recalled.json()["summary"] == "ttl memory"


def test_ttl_validation_rejects_out_of_range(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-validation")
    user = _user_token(headers)
    for bad in (0, -5, 315_360_001):
        resp = client.post(
            "/v1/memory/store",
            json={"user_token": user, "summary": "bad ttl", "ttl_seconds": bad},
            headers=headers,
        )
        assert resp.status_code == 422, (bad, resp.text)


def test_expired_memory_behaves_as_not_found_everywhere(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-expired")
    user = _user_token(headers)
    stored = _store(headers, user, "short lived", ttl_seconds=3600)
    session = stored.json()["session_token"]
    receipt = stored.json()["receipt"]
    memory_id = _memory_id_for(headers, user, session)
    keep = _store(headers, user, "kept forever").json()["session_token"]

    _force_expire(memory_id)

    assert _recall(headers, user, session).status_code == 404

    listed = client.post(
        "/v1/memory/list", json={"user_token": user}, headers=headers
    )
    assert listed.status_code == 200
    listed_ids = [s["memory_id"] for s in listed.json()["sessions"]]
    assert memory_id not in listed_ids
    assert listed.json()["total_count"] == 1

    verify = client.post(
        "/v1/memory/verify",
        json={"user_token": user, "session_token": session},
        headers=headers,
    )
    assert verify.status_code == 404

    update = client.post(
        "/v1/memory/update",
        json={
            "user_token": user,
            "session_token": session,
            "summary": "too late",
        },
        headers=headers,
    )
    assert update.status_code == 404

    delete = client.post(
        "/v1/memory/delete",
        json={"user_token": user, "session_token": session},
        headers=headers,
    )
    assert delete.status_code == 404

    public = client.post(
        "/v1/memory/public-verify",
        json={
            "memory_id": memory_id,
            "content_sha256": receipt["content_sha256"],
            "signature": receipt["signature"],
            "key_id": receipt["key_id"],
            "issued_at": receipt["issued_at"],
            "algorithm": receipt["algorithm"],
        },
    )
    assert public.status_code == 200
    assert public.json()["status"] == "no_receipt"

    # The never-expiring neighbour is untouched.
    assert _recall(headers, user, keep).status_code == 200


def test_purge_removes_expired_rows_only(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-purge")
    user = _user_token(headers)
    doomed = _store(headers, user, "doomed", ttl_seconds=60).json()["session_token"]
    _store(headers, user, "immortal")
    alive = _store(headers, user, "alive ttl", ttl_seconds=3600).json()[
        "session_token"
    ]
    doomed_id = _memory_id_for(headers, user, doomed)
    _force_expire(doomed_id)

    with TestingSessionLocal() as db:
        assert purge_expired_once(db) == 1
        assert (
            db.query(MemoryRecord).filter(MemoryRecord.id == doomed_id).first()
            is None
        )
        assert db.query(MemoryRecord).count() == 2
        # Idempotent: a second sweep finds nothing.
        assert purge_expired_once(db) == 0

    assert _recall(headers, user, doomed).status_code == 404
    assert _recall(headers, user, alive).status_code == 200


def test_purge_decrements_memories_counter_when_present(api_client):
    """0014 counter interaction: purge keeps memories_count exact
    (floored at 0) when the column exists, and is a no-op without it."""
    headers, tenant_id = _make_tenant_key("ttl-counter")
    user = _user_token(headers)
    first = _store(headers, user, "counter one", ttl_seconds=60).json()[
        "session_token"
    ]
    second = _store(headers, user, "counter two", ttl_seconds=60).json()[
        "session_token"
    ]
    _force_expire(_memory_id_for(headers, user, first))
    _force_expire(_memory_id_for(headers, user, second))

    with TestingSessionLocal() as db:
        bind = db.get_bind()
        columns = {
            c["name"] for c in inspect(bind).get_columns("tenant_subscriptions")
        }
        if "memories_count" not in columns:
            # SQLite create_all schema (models predate 0014): add the
            # column the way migration 0014 does. PG test DBs are
            # built by migrations and already have it.
            db.execute(
                text(
                    "ALTER TABLE tenant_subscriptions "
                    "ADD COLUMN memories_count INTEGER NOT NULL DEFAULT 0"
                )
            )
            db.commit()
        # Counter deliberately below the deletion count: the floored
        # decrement must land on 0, never negative.
        db.execute(
            text(
                "UPDATE tenant_subscriptions SET memories_count = 1 "
                "WHERE tenant_id = :tid"
            ),
            {"tid": tenant_id},
        )
        db.commit()

        assert purge_expired_once(db) == 2
        remaining = db.execute(
            text(
                "SELECT memories_count FROM tenant_subscriptions "
                "WHERE tenant_id = :tid"
            ),
            {"tid": tenant_id},
        ).scalar_one()
        assert remaining == 0


def test_idempotent_replay_before_expiry_returns_original(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-replay-live")
    user = _user_token(headers)
    idem = dict(headers, **{"Idempotency-Key": "ttl-replay-key-1"})
    payload = {"user_token": user, "summary": "replay me", "ttl_seconds": 3600}
    first = client.post("/v1/memory/store", json=payload, headers=idem)
    assert first.status_code == 201, first.text
    second = client.post("/v1/memory/store", json=payload, headers=idem)
    assert second.status_code == 201, second.text
    assert second.json()["session_token"] == first.json()["session_token"]
    assert second.json()["receipt"] == first.json()["receipt"]
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1


def test_idempotent_replay_after_expiry_creates_fresh(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-replay-expired")
    user = _user_token(headers)
    idem = dict(headers, **{"Idempotency-Key": "ttl-replay-key-2"})
    payload = {"user_token": user, "summary": "phoenix", "ttl_seconds": 3600}
    first = client.post("/v1/memory/store", json=payload, headers=idem)
    assert first.status_code == 201, first.text
    session = first.json()["session_token"]
    old_id = _memory_id_for(headers, user, session)
    _force_expire(old_id)

    # Replay after expiry (corpse not yet purged): the expired row is
    # removed inline and a fresh memory is created under the same
    # derived session token.
    replay = client.post("/v1/memory/store", json=payload, headers=idem)
    assert replay.status_code == 201, replay.text
    assert replay.json()["session_token"] == session
    new_id = _memory_id_for(headers, user, session)
    assert new_id != old_id
    with TestingSessionLocal() as db:
        assert db.query(MemoryRecord).count() == 1
        record = db.query(MemoryRecord).filter(MemoryRecord.id == new_id).one()
        assert record.expires_at > utc_now()
    assert _recall(headers, user, session).status_code == 200


def test_store_over_expired_session_token_creates_fresh(api_client):
    headers, _tenant_id = _make_tenant_key("ttl-session-reuse")
    user = _user_token(headers)
    fixed = "sess_ttl_reuse_fixed_token_123456"
    first = _store(
        headers, user, "first incarnation", session_token=fixed, ttl_seconds=60
    )
    assert first.status_code == 201
    _force_expire(_memory_id_for(headers, user, fixed))

    second = client.post(
        "/v1/memory/store",
        json={
            "user_token": user,
            "session_token": fixed,
            "summary": "second incarnation",
        },
        headers=headers,
    )
    assert second.status_code == 201, second.text
    recalled = _recall(headers, user, fixed)
    assert recalled.status_code == 200
    assert recalled.json()["summary"] == "second incarnation"


# --- HEAD --------------------------------------------------------------------------


def _assert_head_ok(path):
    resp = client.head(path)
    assert resp.status_code == 200, (path, resp.status_code)
    assert resp.content == b""
    assert resp.headers["content-security-policy"]
    assert resp.headers["strict-transport-security"] == (
        "max-age=31536000; includeSubDomains"
    )
    return resp


def test_head_on_public_get_routes(api_client):
    _assert_head_ok("/")
    _assert_head_ok("/health")
    _assert_head_ok("/ready")
    # /verify exists only when the SPA is built; without web/dist its
    # GET 404s and HEAD must mirror that instead of inventing a 200.
    verify_head = client.head("/verify")
    verify_get = client.get("/verify")
    assert verify_head.status_code == verify_get.status_code
    if WEB_DIST.exists():
        assert verify_head.status_code == 200
        assert verify_head.content == b""
        assert verify_head.headers["content-security-policy"]
        assert verify_head.headers["strict-transport-security"]


def test_head_on_post_only_route_stays_405(api_client):
    resp = client.head("/v1/memory/store")
    assert resp.status_code == 405


def test_head_on_unknown_path_stays_404(api_client):
    resp = client.head("/no-such-page-xyz")
    assert resp.status_code == 404
    assert resp.content == b""


def test_get_health_unchanged_by_head_support(api_client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


# --- entrypoint ----------------------------------------------------------------------


def test_entrypoint_script_is_valid_and_orders_migration_first():
    script = REPO_ROOT / "scripts" / "docker-entrypoint.sh"
    result = subprocess.run(
        ["sh", "-n", str(script)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    text_body = script.read_text()
    assert "set -e" in text_body
    migrate_at = text_body.index("python -m alembic upgrade head")
    serve_at = text_body.index("exec uvicorn main:app")
    assert migrate_at < serve_at
    assert '--host 0.0.0.0' in text_body
    assert '"${PORT:-8000}"' in text_body


def test_dockerfile_and_railway_wire_the_entrypoint():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text()
    assert 'ENTRYPOINT ["sh", "scripts/docker-entrypoint.sh"]' in dockerfile
    assert "chmod +x /app/scripts/docker-entrypoint.sh" in dockerfile
    railway = (REPO_ROOT / "railway.json").read_text()
    assert "sh scripts/docker-entrypoint.sh" in railway


# --- migrations 0015/0016 ------------------------------------------------------------


def _alembic_config(sqlalchemy_url):
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", sqlalchemy_url)
    return cfg


def test_migrations_0015_0016_round_trip(tmp_path, api_client, monkeypatch):
    from alembic import command

    from app.config import clear_settings_cache

    url = f"sqlite:///{tmp_path / 'pr-f-migrations.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    clear_settings_cache()
    cfg = _alembic_config(url)
    engine = create_engine(url)

    def columns(table):
        return {c["name"] for c in inspect(engine).get_columns(table)}

    def version():
        with engine.connect() as conn:
            return conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()

    command.upgrade(cfg, "0014_subscription_memory_counter")
    assert "prev_hash" not in columns("audit_events")
    assert "expires_at" not in columns("memory_records")

    command.upgrade(cfg, "head")
    assert version() == "0016_memory_ttl"
    assert {"prev_hash", "event_hash"} <= columns("audit_events")
    assert "expires_at" in columns("memory_records")
    index_names = {
        idx["name"] for idx in inspect(engine).get_indexes("memory_records")
    }
    assert "ix_memory_records_expires_at" in index_names

    command.downgrade(cfg, "0014_subscription_memory_counter")
    assert version() == "0014_subscription_memory_counter"
    assert "prev_hash" not in columns("audit_events")
    assert "event_hash" not in columns("audit_events")
    assert "expires_at" not in columns("memory_records")

    command.upgrade(cfg, "head")
    assert version() == "0016_memory_ttl"
    assert {"prev_hash", "event_hash"} <= columns("audit_events")
    assert "expires_at" in columns("memory_records")
    engine.dispose()
