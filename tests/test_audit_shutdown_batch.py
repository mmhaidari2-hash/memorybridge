"""Regression tests: audit shutdown drain (Q2b), batch commits (Q2c),
and auth-failure audit rows (F1a-auth) — hard test round 2, 1 Dec 2026.

Q2b — the audit worker was a daemon thread: a SIGTERM with a non-empty
queue killed it mid-write and ~180 rows vanished UNCOUNTED on every
deploy/restart. The worker is now non-daemon and joined from the
lifespan shutdown path; rows still queued past the bounded drain timeout
are counted in ``memorybridge_audit_write_failures_total`` + ERROR-logged.

Q2c — the worker did one fsync-bound commit per row (~25-62 rows/s on
the live host in round 2; ~18 rows/s for 500 rows against file-backed
SQLite on a real disk — measured with /tmp/audit_bench.py before this
change). It now writes up to 100 events per transaction, with a 50ms
linger for stragglers.

F1a-auth — failed auth attempts wrote no audit row. When the presented
key resolves to an existing tenant the failure is now audited
(``auth.verify_failed``, outcome = the failure reason, e.g.
``key_not_active`` / ``tenant_not_active`` / ``hash_mismatch``,
actor_id = key prefix only, never the full key). When no tenant is identifiable the attempt is only
logged to the security logger — fabricating a tenant_id would violate
the audit FK and misattribute an attacker's guess to an innocent tenant.
"""

import logging
import re
import threading
import time

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app import audit as audit_module
from app.config import api_key_prefix, hash_service_api_key, hash_service_api_key_v1
from app.database import Base, get_db, set_session_factory
from app.metrics import metrics
from app.models import AuditEvent, ServiceApiKey, Tenant
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    USE_POSTGRES,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine.

    Same reason as test_pool_audit_hardening._bind_conftest_db: other
    test modules rebind the shared session factory, and without this the
    background worker would write into another module's database.
    """
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _failures_total() -> float:
    """Current value of the audit-write-failures counter (0 if never hit)."""
    rendered = metrics.render_prometheus()
    match = re.search(r"memorybridge_audit_write_failures_total (\d+(?:\.\d+)?)", rendered)
    return float(match.group(1)) if match else 0.0


def _make_tenant(slug="audit-drain-co"):
    resp = client.post(
        "/v1/admin/tenants",
        json={"name": "Audit Drain Co", "slug": slug},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _make_key(tenant_id, name="production"):
    resp = client.post(
        f"/v1/admin/tenants/{tenant_id}/keys",
        json={"name": name},
        headers=ADMIN_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _enqueue(tenant_id, n, prefix="q2"):
    """Enqueue ``n`` audit events. Callers set the grace wait to 0 via
    monkeypatch when they want a fast bulk load (never mutate the module
    global here — it would leak into later tests)."""
    for i in range(n):
        audit_module.record_audit(
            tenant_id=tenant_id,
            actor_type="service_key",
            actor_id="q2-test",
            action="test.batch",
            outcome="success",
            resource_type="memory",
            resource_id=f"{prefix}-{i:04d}",
        )


# --- Q2c: batch commits ----------------------------------------------------


def test_batch_500_rows_land_exactly_once_in_fifo_order(api_client, monkeypatch):
    """500 enqueued events land exactly once, in FIFO order, in a handful
    of transactions — not one commit per row."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    _bind_conftest_db()  # the admin calls above queued audit rows too
    audit_module.flush_audit(timeout=5)

    batch_calls = []
    orig_write = audit_module._write_batch_once

    def _counting_write(payloads):
        batch_calls.append(len(payloads))
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _counting_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    started = time.monotonic()
    _enqueue(tenant_id, 500)
    assert audit_module.flush_audit(timeout=30) is True
    drain_seconds = time.monotonic() - started

    with TestingSessionLocal() as db:
        count = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.batch")
            .count()
        )
        # FIFO order: SQLite has rowid (insertion order); Postgres does
        # not. There, created_at is a per-row wall-clock default set at
        # INSERT time, so it is non-decreasing in insertion order, and
        # resource_id (q2-0000..q2-0499, monotonic in enqueue order)
        # breaks any same-microsecond ties in enqueue order.
        order_by = (
            "created_at, resource_id"
            if USE_POSTGRES
            else "rowid"
        )
        rows = db.execute(
            text(
                "SELECT resource_id FROM audit_events "
                f"WHERE action = 'test.batch' ORDER BY {order_by}"
            )
        ).fetchall()
    assert count == 500
    assert [r[0] for r in rows] == [f"q2-{i:04d}" for i in range(500)]
    # 500 rows in ceil(500/100) = 5 transactions; a per-row worker would
    # have made 500. The batch size is the documented choice (100).
    assert batch_calls == [100, 100, 100, 100, 100]
    # G17 (Phase B Wave 1): bound loosened 10s -> 15s. The pre-batch
    # worker drained 500 rows at ~18 rows/s on a real disk (~27s); 15s
    # still catches that regression, while a loaded shared host no
    # longer flakes a drain that is a handful of commits here.
    assert drain_seconds < 15


def test_batch_drain_is_fast_on_file_backed_sqlite(api_client, tmp_path, monkeypatch):
    """Same 500 rows against file-backed SQLite: the batched worker must
    drain a file DB (real commits, real transactions) quickly and exactly.
    The wall-clock before/after contrast lives in the benchmark runs, not
    here: pytest's tmp_path is tmpfs, where fsync is a no-op, so a
    per-row worker looks fast on it. On a real disk the same script
    measured ~27s before batching (18 rows/s) — see the fix report."""
    _bind_conftest_db()
    db_file = tmp_path / "bench.db"
    file_engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(bind=file_engine)
    FileSessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=file_engine
    )
    with FileSessionLocal() as db:
        db.add(Tenant(id="file-tenant", slug="file", name="File"))
        db.commit()
    audit_module.flush_audit(timeout=5)
    set_session_factory(FileSessionLocal)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)
    try:
        started = time.monotonic()
        for i in range(500):
            audit_module.record_audit(
                tenant_id="file-tenant",
                actor_type="service_key",
                actor_id="q2-test",
                action="test.batch",
                outcome="success",
                resource_type="memory",
                resource_id=f"q2-{i:04d}",
            )
        assert audit_module.flush_audit(timeout=60) is True
        drain_seconds = time.monotonic() - started
        with FileSessionLocal() as db:
            assert db.query(AuditEvent).count() == 500
    finally:
        audit_module.flush_audit(timeout=5)
        set_session_factory(TestingSessionLocal)
        app.dependency_overrides[get_db] = override_get_db
        file_engine.dispose()
    # Before batching: ~27s on a real disk. After: a few commits.
    # G17 (Phase B Wave 1): bound loosened 10s -> 15s — same reasoning
    # as the in-memory batch test above (pre-batch ~27s still caught).
    assert drain_seconds < 15


def test_grace_wait_still_lands_row_before_record_audit_returns(api_client):
    """The 50ms batch linger must not break the 0.5s grace wait: a single
    row is still present the moment record_audit returns."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="q2-test",
        action="test.grace",
        outcome="success",
        resource_type="memory",
        resource_id="grace-1",
    )
    with TestingSessionLocal() as db:
        assert (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.grace")
            .count()
            == 1
        )


# --- Q2b: graceful shutdown drain ------------------------------------------


def test_worker_thread_is_not_daemon(api_client):
    """A daemon worker is what SIGTERM used to kill mid-write; the
    worker must survive until it is joined on shutdown."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="q2-test",
        action="test.daemon",
        outcome="success",
    )
    assert audit_module.flush_audit(timeout=5) is True
    thread = audit_module._worker_thread
    assert thread is not None and thread.is_alive()
    assert thread.daemon is False


def test_shutdown_drains_backed_up_queue(api_client, monkeypatch):
    """Backed-up queue + real shutdown drain: the worker is blocked, 50
    rows are queued, the block is released, shutdown drains them all —
    written + counted-as-failed == enqueued, with zero counted loss."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    release = threading.Event()
    orig_write = audit_module._write_batch_once

    def _blocked_write(payloads):
        assert release.wait(timeout=30), "blocked write was never released"
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _blocked_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    _enqueue(tenant_id, 50)
    threading.Timer(0.5, release.set).start()

    started = time.monotonic()
    assert audit_module.shutdown_audit(timeout=10) is True
    # G17 (Phase B Wave 1): bound loosened 10s -> 15s. shutdown_audit
    # itself is capped by its own 10s budget, so this asserts the call
    # did not blow materially past its budget (a hang would); the
    # release-after-0.5s drain underneath is normally ~1s.
    assert time.monotonic() - started < 15

    with TestingSessionLocal() as db:
        count = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.batch")
            .count()
        )
    assert count == 50
    assert _failures_total() == failures_before  # 0 uncounted loss
    # Subsystem re-arms: a later record_audit still works.
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="q2-test",
        action="test.rearm",
        outcome="success",
    )
    assert audit_module.flush_audit(timeout=5) is True
    with TestingSessionLocal() as db:
        assert (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.rearm")
            .count()
            == 1
        )


def test_lifespan_shutdown_drains_backed_up_queue(api_client, monkeypatch):
    """Same drain through the REAL lifespan shutdown path (what SIGTERM
    triggers via uvicorn), not just a direct shutdown_audit() call."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    release = threading.Event()
    orig_write = audit_module._write_batch_once

    def _blocked_write(payloads):
        assert release.wait(timeout=30), "blocked write was never released"
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _blocked_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    _enqueue(tenant_id, 20)
    threading.Timer(0.5, release.set).start()
    with TestClient(app):
        pass  # entering starts lifespan; exiting runs shutdown_audit()

    with TestingSessionLocal() as db:
        count = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.batch")
            .count()
        )
    assert count == 20
    assert _failures_total() == failures_before


def test_shutdown_timeout_counts_leftover_rows(api_client, monkeypatch, caplog):
    """Drain budget exhausted: rows still queued are COUNTED + logged,
    and shutdown returns quickly instead of hanging. The in-flight batch
    is the worker's to finish or count, so written + counted == enqueued
    once it exits."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    release = threading.Event()
    orig_write = audit_module._write_batch_once

    def _blocked_write(payloads):
        assert release.wait(timeout=30), "blocked write was never released"
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _blocked_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    try:
        _enqueue(tenant_id, 250)
        # Worker takes the first batch (100) and blocks; 150 stay queued.
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            started = time.monotonic()
            assert audit_module.shutdown_audit(timeout=1) is False
            elapsed = time.monotonic() - started
        # G17 (Phase B Wave 1): upper bound loosened 5s -> 10s; lower
        # bound 0.9s UNCHANGED (it proves the call actually waited out
        # the 1s drain budget instead of returning instantly). A hang
        # is what this guards — the old loss mode never returned at
        # all — and 10s still catches a shutdown that ignores its
        # budget, while a loaded host no longer flakes the bound.
        assert 0.9 <= elapsed < 10  # bounded: waited out the budget, no hang
        # The 150 still-queued rows are counted, not silently lost.
        assert _failures_total() == failures_before + 150
        assert "audit_shutdown_dropped count=150" in caplog.text
        release.set()
        # Let the in-flight batch finish, then join the worker.
        assert audit_module.shutdown_audit(timeout=10) is True
        assert audit_module.flush_audit(timeout=5) is True
        with TestingSessionLocal() as db:
            written = (
                db.query(AuditEvent)
                .filter(AuditEvent.action == "test.batch")
                .count()
            )
        # 100 written (in-flight batch) + 150 counted == 250 enqueued.
        assert written == 100
        assert _failures_total() == failures_before + 150
    finally:
        # Always release the blocked writer and restore the shared,
        # process-global failure counter: this test deliberately creates
        # counted losses, and later tests (notably the Q2 pool test)
        # assert the counter stays silent in THEIR scenario. The
        # assertions above already verified the delta; the reset only
        # restores shared state.
        release.set()
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()

    # Subsystem re-arms after the reset: a later record_audit still works
    # (covered by the tests that follow this file alphabetically).


def test_metrics_exposes_audit_queue_depth_gauge(api_client):
    """A backlog must be visible in /metrics, not only in the logs."""
    _bind_conftest_db()
    audit_module.flush_audit(timeout=5)
    # PR-B: /metrics requires the admin key; gauge unchanged.
    response = client.get("/metrics", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    assert "memorybridge_audit_queue_depth 0" in response.text


# --- F1a-auth: audit auth failures with an identifiable tenant -------------


def _auth_verify_failed_rows():
    with TestingSessionLocal() as db:
        rows = (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "auth.verify_failed")
            .all()
        )
        return [
            {
                "tenant_id": r.tenant_id,
                "actor_type": r.actor_type,
                "actor_id": r.actor_id,
                "outcome": r.outcome,
                "resource_type": r.resource_type,
                "resource_id": r.resource_id,
            }
            for r in rows
        ]


def _auth_with_key(plaintext):
    return client.post(
        "/v1/auth/token",
        json={"full_name": "F1a User"},
        headers={"X-MemoryBridge-Key": plaintext},
    )


def test_revoked_key_failure_is_audited_without_leaking_key(api_client):
    """A revoked key's row (and tenant) exist, so the 401 is audited —
    actor_id is the key prefix only; the full key appears nowhere."""
    _bind_conftest_db()
    tenant = _make_tenant()
    created = _make_key(tenant["id"])
    plaintext = created["api_key"]
    prefix = created["key_prefix"]
    assert prefix == api_key_prefix(plaintext)

    revoke = client.post(
        f"/v1/admin/keys/{created['id']}/revoke", headers=ADMIN_HEADERS
    )
    assert revoke.status_code == 200, revoke.text
    audit_module.flush_audit(timeout=5)

    response = _auth_with_key(plaintext)
    assert response.status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["tenant_id"] == tenant["id"]
    assert row["actor_type"] == "service_key"
    assert row["actor_id"] == prefix
    assert row["outcome"] == "key_not_active"
    assert row["resource_id"] == created["id"]
    assert plaintext not in str(row.values())


def test_hash_mismatch_key_failure_is_audited(api_client):
    """A key whose stored hash matches only the other version's formula
    fails closed — the row exists, so the tenant is identifiable and the
    401 is audited."""
    _bind_conftest_db()
    tenant = _make_tenant()
    plaintext = "mbs_f1a_mismatch_key_abcdefghijklmnopqrstuvwxyz"
    db = TestingSessionLocal()
    try:
        db.add(
            ServiceApiKey(
                tenant_id=tenant["id"],
                name="mismatched",
                key_prefix=api_key_prefix(plaintext),
                # v2 hash stored under a v1 version: lookup finds the row,
                # version-aware verification fails.
                key_hash=hash_service_api_key(plaintext),
                key_hash_version=1,
                status="active",
            )
        )
        db.commit()
    finally:
        db.close()

    response = _auth_with_key(plaintext)
    assert response.status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == tenant["id"]
    assert rows[0]["actor_id"] == api_key_prefix(plaintext)
    assert rows[0]["outcome"] == "hash_mismatch"


def test_suspended_tenant_key_failure_is_audited(api_client):
    """Suspending a tenant suspends its keys too, so presenting one is a
    401 with reason ``key_not_active`` (the key-status check fires
    before the tenant-status check). The ``tenant_not_active`` reason
    is reachable via the env-key path instead — see
    test_audit_loss_counting_b9.py."""
    _bind_conftest_db()
    tenant = _make_tenant()
    created = _make_key(tenant["id"])
    suspended = client.post(
        f"/v1/admin/tenants/{tenant['id']}/suspend", headers=ADMIN_HEADERS
    )
    assert suspended.status_code == 200, suspended.text
    audit_module.flush_audit(timeout=5)

    response = _auth_with_key(created["api_key"])
    assert response.status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == tenant["id"]
    assert rows[0]["outcome"] == "key_not_active"


def test_unknown_key_failure_is_logged_not_audited(api_client, caplog):
    """A garbage key resolves to no tenant: no audit row is fabricated
    (the audit FK forbids it) — the attempt is only security-logged,
    with the key prefix, never the full key."""
    _bind_conftest_db()
    garbage = "mbs_garbage_key_that_matches_nothing_abcdefghijklmnop"
    with caplog.at_level(logging.WARNING, logger="memorybridge.security"):
        response = _auth_with_key(garbage)
    assert response.status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    assert _auth_verify_failed_rows() == []
    assert "auth_verify_failed reason=unknown_key" in caplog.text
    assert garbage not in caplog.text


def test_missing_key_failure_is_logged_not_audited(api_client, caplog):
    """No key at all: nothing to attribute to a tenant, so no audit row
    — only a security-log line."""
    _bind_conftest_db()
    with caplog.at_level(logging.WARNING, logger="memorybridge.security"):
        response = client.post("/v1/auth/token", json={"full_name": "Nobody"})
    assert response.status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    assert _auth_verify_failed_rows() == []
    assert "auth_verify_failed reason=missing_key" in caplog.text
