"""B9 — audit-worker loss counting (G5) + deep-queue drain proof (R3-I2)
+ auth-failure reason in the audit row (R3-I3). Phase B Wave 1.

G5: the happy path and the drain-timeout path were already tested, but
every OTHER loss-counting branch was uncovered (``app/audit.py`` 83% in
the Phase A audit): batch-write exception/rollback, worker-error
catch-all, shutdown-during-retry counting, audit-during-shutdown
counting, queue-full drop, and the ``_shutdown_at_exit`` backstop.
Each test below pins its branch by fault injection — the established
pattern in ``tests/test_audit_shutdown_batch.py`` (monkeypatch the
writer, block it, shrink the queue) — and asserts the loss is COUNTED
(``memorybridge_audit_write_failures_total`` increments), not silent.

G20: ``_write_event_once`` is deleted in this piece (zero callers,
verified by grep); its absence is pinned by
``test_write_event_once_is_gone`` below.

R3-I2: the round-3 deep-queue drain was unit-test-only (queue reached
depth 21). ``test_deep_queue_drain_depth_25_loses_nothing`` fills the
queue to depth 25 — past the round-3 number — behind a blocked writer
and shuts down: the code drains it fully (0 lost rows, counter stays
0). That is the outcome the code actually gives, and it is what the
test asserts.

R3-I3: the auth audit row used to carry the generic outcome ``failed``
while the reason (``tenant_not_active`` vs ``key_not_active``) lived
only in the security log. Product change in this piece (see
``app/service_auth.py::_audit_or_log_auth_failure``): the audited
row's ``outcome`` now IS the reason. That needs no schema change —
``AuditEvent.outcome`` is a free-form ``String(32)``, every reason
fits, there is no audit-read API — and it follows the codebase's own
convention (402 audits carry the error code as outcome; ``memory.*``
outcomes are ``not_found`` / ``conflict`` / ``decrypt_error``). The
tests below pin the reason per failure kind, including the one case
that only the env-key path can reach (``tenant_not_active``).

Timing: no test here sleeps on a wall clock to pass. Blocked writers
are released via ``threading.Event``; retry backoffs are shrunk via
monkeypatch to 10ms; the only time bounds are generous timeouts
(``flush_audit``/``shutdown_audit``/``Event.wait`` with 10s) that
fail loudly on a hang rather than flaking on a slow host. Tests that
deliberately create counted losses restore the shared, process-global
failure counter with ``metrics.reset()`` in a ``finally:`` block, the
same convention as ``test_audit_shutdown_batch.py``.
"""

import functools
import logging
import threading

import pytest

from app import audit as audit_module
from app.bootstrap import ensure_default_tenant
from app.config import api_key_prefix
from app.database import get_db, set_session_factory
from app.metrics import metrics
from app.models import AuditEvent, Tenant
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_API_KEY,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
    override_get_db,
)


def _bind_conftest_db():
    """Point the audit worker (and get_db) at conftest's engine."""
    audit_module.flush_audit(timeout=5)
    set_session_factory(TestingSessionLocal)
    app.dependency_overrides[get_db] = override_get_db


def _failures_total() -> float:
    """Current value of the audit-write-failures counter (0 if never hit)."""
    import re

    rendered = metrics.render_prometheus()
    match = re.search(
        r"memorybridge_audit_write_failures_total (\d+(?:\.\d+)?)", rendered
    )
    return float(match.group(1)) if match else 0.0


def _make_tenant(slug="b9-audit-co"):
    resp = client.post(
        "/v1/admin/tenants",
        json={"name": "B9 Audit Co", "slug": slug},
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


def _enqueue(tenant_id, n, prefix="b9"):
    for i in range(n):
        audit_module.record_audit(
            tenant_id=tenant_id,
            actor_type="service_key",
            actor_id="b9-test",
            action="test.batch",
            outcome="success",
            resource_type="memory",
            resource_id=f"{prefix}-{i:04d}",
        )


def _batch_row_count():
    with TestingSessionLocal() as db:
        return (
            db.query(AuditEvent)
            .filter(AuditEvent.action == "test.batch")
            .count()
        )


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
                "actor_id": r.actor_id,
                "outcome": r.outcome,
                "resource_id": r.resource_id,
            }
            for r in rows
        ]


def _auth_with_key(plaintext):
    return client.post(
        "/v1/auth/token",
        json={"full_name": "B9 User"},
        headers={"X-MemoryBridge-Key": plaintext},
    )


def _payload(**overrides):
    payload = {
        "tenant_id": "b9-tenant",
        "actor_type": "service_key",
        "actor_id": "b9-test",
        "action": "test.batch",
        "outcome": "success",
        "resource_type": "memory",
        "resource_id": "b9-0000",
        "request_id": None,
    }
    payload.update(overrides)
    return payload


# --- G5: _write_batch_once failure -> rollback + raise (audit.py:153-155) ---


class _FakeSession:
    """Stand-in for a DB session: records add/commit/rollback/close."""

    def __init__(self, *, fail_on_commit=False):
        self.fail_on_commit = fail_on_commit
        self.added = []
        self.rollback_called = False
        self.close_called = False

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        if self.fail_on_commit:
            raise RuntimeError("simulated commit failure")

    def rollback(self):
        self.rollback_called = True

    def close(self):
        self.close_called = True


def test_write_batch_once_failure_rolls_back_and_raises(api_client, monkeypatch):
    """A commit failure inside ``_write_batch_once`` rolls the batch
    back, closes the session, and re-raises — the batch must never
    half-land, and the worker must see the failure so it can retry /
    count it."""
    fake = _FakeSession(fail_on_commit=True)
    monkeypatch.setattr(
        audit_module.db_module, "create_session", lambda: fake
    )
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        audit_module._write_batch_once([_payload()])
    assert len(fake.added) == 1
    assert isinstance(fake.added[0], AuditEvent)
    assert fake.rollback_called is True
    assert fake.close_called is True


def test_write_batch_once_success_does_not_roll_back(api_client, monkeypatch):
    """The control case: a good commit neither rolls back nor leaks the
    session — rollback is failure-only."""
    fake = _FakeSession(fail_on_commit=False)
    monkeypatch.setattr(
        audit_module.db_module, "create_session", lambda: fake
    )
    audit_module._write_batch_once([_payload(), _payload(resource_id="b9-0001")])
    assert len(fake.added) == 2
    assert fake.rollback_called is False
    assert fake.close_called is True


# --- G5: retry exhaustion counts every row exactly once (audit.py:237-244) ---


def test_retry_exhausted_rows_are_counted_exactly_once(
    api_client, monkeypatch, caplog
):
    """A batch whose writes keep failing is retried, then counted once
    per row (``reason=retry_exhausted``) — never silently dropped, never
    counted twice. The worker survives: a later good write still lands."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    orig_write = audit_module._write_batch_once
    state = {"failing": True}

    def _flaky_write(payloads):
        # Fail every call while the flag is set (however the two rows
        # split into batches, each batch exhausts its 3 attempts and
        # is counted); delegate to the real writer once it clears.
        if state["failing"]:
            raise RuntimeError("simulated pool failure")
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _flaky_write)
    # 2 delays -> 3 attempts per batch; 10ms each keeps the test fast.
    monkeypatch.setattr(
        audit_module, "AUDIT_RETRY_DELAYS_SECONDS", (0.01, 0.01)
    )
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    try:
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            _enqueue(tenant_id, 2)
            assert audit_module.flush_audit(timeout=10) is True
        assert _failures_total() == failures_before + 2
        assert "reason=retry_exhausted" in caplog.text
        assert _batch_row_count() == 0  # both rows lost, both counted
        # Worker survived the exhausted retries: a good write lands.
        state["failing"] = False
        audit_module.record_audit(
            tenant_id=tenant_id,
            actor_type="service_key",
            actor_id="b9-test",
            action="test.batch",
            outcome="success",
            resource_type="memory",
            resource_id="b9-after",
        )
        assert audit_module.flush_audit(timeout=10) is True
        assert _batch_row_count() == 1
        assert audit_module._worker_thread is not None
        assert audit_module._worker_thread.is_alive()
    finally:
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()


# --- G5: shutdown during retry counts the batch (audit.py:257-259) ---------


def test_shutdown_during_retry_counts_batch(api_client, monkeypatch, caplog):
    """A batch in backoff when shutdown is signalled aborts its retries
    and is counted (``reason=shutdown_during_retry``) instead of being
    retried past the drain budget or dropped silently."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    entered = threading.Event()

    def _failing_write(payloads):
        entered.set()
        raise RuntimeError("simulated pool failure")

    monkeypatch.setattr(audit_module, "_write_batch_once", _failing_write)
    # One long delay: attempt 1 fails, then the worker sits in
    # stop.wait(30) until shutdown interrupts it.
    monkeypatch.setattr(audit_module, "AUDIT_RETRY_DELAYS_SECONDS", (30.0,))
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    try:
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            _enqueue(tenant_id, 2)
            assert entered.wait(timeout=10), "worker never attempted a write"
            # shutdown_audit sets the stop event, which interrupts the
            # backoff immediately — no 30s wait.
            assert audit_module.shutdown_audit(timeout=10) is True
        assert _failures_total() == failures_before + 2
        assert "reason=shutdown_during_retry" in caplog.text
        assert _batch_row_count() == 0  # both rows lost, both counted
    finally:
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()


# --- G5: worker-error catch-all counts the batch, worker survives ---------


def test_worker_error_counts_batch_and_worker_survives(
    api_client, monkeypatch, caplog
):
    """Anything escaping ``_write_batch_with_retries`` itself (a bug, not
    a DB failure) is caught by the worker's catch-all: the batch is
    counted (``reason=worker_error``) and the worker keeps draining —
    one bad batch must not kill the writer."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    orig_retries = audit_module._write_batch_with_retries
    calls = {"n": 0}

    def _buggy_retries(batch, stop):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated worker bug")
        return orig_retries(batch, stop)

    monkeypatch.setattr(
        audit_module, "_write_batch_with_retries", _buggy_retries
    )
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    try:
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            _enqueue(tenant_id, 1)
            assert audit_module.flush_audit(timeout=10) is True
        assert _failures_total() == failures_before + 1
        assert "audit_worker_error count=1" in caplog.text
        assert "reason=worker_error" in caplog.text
        assert _batch_row_count() == 0  # the bad batch is lost, counted
        thread = audit_module._worker_thread
        assert thread is not None and thread.is_alive()
        # Same worker, still draining: a later good write lands.
        audit_module.record_audit(
            tenant_id=tenant_id,
            actor_type="service_key",
            actor_id="b9-test",
            action="test.batch",
            outcome="success",
            resource_type="memory",
            resource_id="b9-after",
        )
        assert audit_module.flush_audit(timeout=10) is True
        assert _batch_row_count() == 1
        assert audit_module._worker_thread is thread
    finally:
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()


# --- G5: queue-full drop is counted + logged (audit.py:510-520) ------------


def test_queue_full_drop_is_counted_and_logged(api_client, monkeypatch, caplog):
    """A bounded queue that fills drops the new event instead of
    blocking the request thread — but the drop is counted (+1) and
    ERROR-logged (``reason=queue_full``). The rows already queued are
    unaffected: they still land once the writer is released."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    release = threading.Event()
    entered = threading.Event()
    orig_write = audit_module._write_batch_once

    def _blocked_write(payloads):
        entered.set()
        assert release.wait(timeout=30), "blocked write was never released"
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _blocked_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)
    # Shrink the queue: 1 in-flight batch + 2 queued = full.
    monkeypatch.setattr(audit_module._audit_queue, "maxsize", 2)

    try:
        _enqueue(tenant_id, 1, prefix="b9-first")
        assert entered.wait(timeout=10), "worker never took the first batch"
        _enqueue(tenant_id, 2, prefix="b9-fill")
        assert audit_module.audit_queue_depth() == 2
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            audit_module.record_audit(
                tenant_id=tenant_id,
                actor_type="service_key",
                actor_id="b9-test",
                action="test.batch",
                outcome="success",
                resource_type="memory",
                resource_id="b9-dropped",
            )
        assert _failures_total() == failures_before + 1
        assert "reason=queue_full" in caplog.text
        release.set()
        assert audit_module.flush_audit(timeout=10) is True
        assert _batch_row_count() == 3  # 1 in-flight + 2 queued; 1 dropped
    finally:
        release.set()
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()


# --- G5: audit during shutdown is counted, not stranded --------------------


def test_record_audit_during_shutdown_is_counted(api_client, caplog):
    """While the worker is gone (``_accepting`` False, the brief window
    inside ``shutdown_audit``), a new event is counted (+1) and
    ERROR-logged (``reason=shutdown``) instead of being stranded in a
    queue nobody drains. Once the subsystem re-arms, recording works
    again."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    audit_module._accepting = False
    try:
        with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
            audit_module.record_audit(
                tenant_id=tenant_id,
                actor_type="service_key",
                actor_id="b9-test",
                action="test.batch",
                outcome="success",
                resource_type="memory",
                resource_id="b9-shutdown",
            )
        assert _failures_total() == failures_before + 1
        assert "reason=shutdown" in caplog.text
        assert audit_module.audit_queue_depth() == 0
    finally:
        audit_module._accepting = True
        metrics.reset()

    # Re-armed: a later record_audit still works.
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="b9-test",
        action="test.batch",
        outcome="success",
        resource_type="memory",
        resource_id="b9-after",
    )
    assert audit_module.flush_audit(timeout=5) is True
    assert _batch_row_count() == 1


# --- G5: _shutdown_at_exit backstop (audit.py:408-415) ----------------------


def test_shutdown_at_exit_is_registered_with_threading_atexit(api_client):
    """The backstop is registered with ``threading._register_atexit``
    (NOT plain ``atexit`` — plain atexit callbacks run after threading
    has started joining non-daemon threads, so they could never stop
    this worker). The registration is a ``functools.partial`` wrapping
    ``_shutdown_at_exit`` in ``threading._threading_atexits``."""
    atexits = threading._threading_atexits
    assert any(
        isinstance(f, functools.partial)
        and f.func is audit_module._shutdown_at_exit
        for f in atexits
    )


def test_shutdown_at_exit_drains_queue(api_client, monkeypatch):
    """Calling the backstop directly drains a backed-up queue exactly
    like ``shutdown_audit``: all rows land, nothing is counted as lost,
    and the subsystem re-arms afterwards."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    _enqueue(tenant_id, 5)
    audit_module._shutdown_at_exit()
    assert _batch_row_count() == 5
    assert _failures_total() == failures_before
    # Re-armed: a later record_audit still works.
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="b9-test",
        action="test.batch",
        outcome="success",
        resource_type="memory",
        resource_id="b9-after",
    )
    assert audit_module.flush_audit(timeout=5) is True
    assert _batch_row_count() == 6


def test_shutdown_at_exit_swallows_shutdown_failure(
    api_client, monkeypatch, caplog
):
    """The backstop never raises: if ``shutdown_audit`` itself blows up
    at interpreter exit, the failure is logged and the exit proceeds —
    an exception here would break process teardown."""
    _bind_conftest_db()
    monkeypatch.setattr(
        audit_module,
        "shutdown_audit",
        lambda timeout=None: (_ for _ in ()).throw(
            RuntimeError("simulated shutdown failure")
        ),
    )
    with caplog.at_level(logging.ERROR, logger="memorybridge.audit"):
        audit_module._shutdown_at_exit()  # must not raise
    assert "audit_shutdown_at_exit_failed" in caplog.text


# --- G20: _write_event_once is gone ----------------------------------------


def test_write_event_once_is_gone():
    """G20: the dead single-row writer is deleted. It had zero callers
    in ``app/``, ``routers/`` and ``tests/`` (grep-verified before
    deletion); the batch writer is the only write path."""
    assert not hasattr(audit_module, "_write_event_once")


# --- Remaining audit.py branches (full coverage of the module) ------------


def test_finish_batch_double_finish_is_swallowed(api_client):
    """``_finish_batch``'s defensive ``ValueError`` branch: finishing
    the same batch twice (e.g. a worker-error path racing the normal
    path) must not kill the worker — the second ``task_done`` raises,
    is swallowed, and the waiter is still unblocked."""
    _bind_conftest_db()
    done = threading.Event()
    audit_module._audit_queue.put((_payload(), done))
    first = audit_module._audit_queue.get(timeout=5)
    batch = [first]
    audit_module._finish_batch(batch, written=False)
    audit_module._finish_batch(batch, written=False)  # must not raise
    assert done.is_set()


def test_collect_batch_linger_expiry_breaks(api_client, monkeypatch):
    """``_collect_batch`` stops waiting for stragglers once the linger
    deadline passes (``remaining <= 0``) and returns the batch as-is.
    The clock is faked so the expiry is deterministic, not a sleep."""
    _bind_conftest_db()
    audit_module.flush_audit(timeout=5)
    done = threading.Event()
    audit_module._audit_queue.put((_payload(), done))
    first = audit_module._audit_queue.get(timeout=5)

    clock = iter([1000.0, 1000.06])
    monkeypatch.setattr(
        "time.monotonic", lambda: next(clock, 1000.06)
    )
    batch = audit_module._collect_batch(first, threading.Event())
    assert batch == [first]
    audit_module._audit_queue.task_done()


def test_flush_audit_timeout_returns_false(api_client):
    """``flush_audit`` returns False (not a hang) when the queue cannot
    drain within the timeout — here because the worker is shut down and
    an item is stranded in the queue."""
    _bind_conftest_db()
    audit_module.shutdown_audit(timeout=5)
    done = threading.Event()
    audit_module._audit_queue.put((_payload(), done))
    try:
        assert audit_module.flush_audit(timeout=0.05) is False
    finally:
        audit_module._audit_queue.get_nowait()
        audit_module._audit_queue.task_done()
    # Subsystem re-arms: a later record_audit still works.
    # Assembly note (B9): the re-arm write must reference a REAL tenant —
    # Postgres enforces the audit_events -> tenants FK, so the fake
    # "b9-tenant" id fails the insert there (SQLite never enforced it).
    tenant_id = _make_tenant()["id"]
    audit_module.record_audit(
        tenant_id=tenant_id,
        actor_type="service_key",
        actor_id="b9-test",
        action="test.batch",
        outcome="success",
        resource_type="memory",
        resource_id="b9-after",
    )
    assert audit_module.flush_audit(timeout=5) is True


# --- R3-I2: deep-queue drain proof -----------------------------------------


def test_deep_queue_drain_depth_25_loses_nothing(api_client, monkeypatch):
    """Round-3 deep-queue drain, proved end to end: the worker is
    blocked, the queue is filled to depth 25 — past the round-3 depth
    of 21 — and shutdown drains it fully. Outcome the code actually
    gives: 0 lost rows (all 26 land, failure counter stays 0), not a
    counted-loss outcome. If the drain budget were exceeded instead,
    the leftover rows would be counted — that path is already pinned
    by ``test_shutdown_timeout_counts_leftover_rows`` (+150)."""
    _bind_conftest_db()
    tenant_id = _make_tenant()["id"]
    audit_module.flush_audit(timeout=5)
    failures_before = _failures_total()

    release = threading.Event()
    entered = threading.Event()
    orig_write = audit_module._write_batch_once

    def _blocked_write(payloads):
        entered.set()
        assert release.wait(timeout=30), "blocked write was never released"
        return orig_write(payloads)

    monkeypatch.setattr(audit_module, "_write_batch_once", _blocked_write)
    monkeypatch.setattr(audit_module, "AUDIT_SYNC_GRACE_SECONDS", 0)

    try:
        _enqueue(tenant_id, 1, prefix="b9-deep-first")
        assert entered.wait(timeout=10), "worker never took the first batch"
        _enqueue(tenant_id, 25, prefix="b9-deep")
        depth = audit_module.audit_queue_depth()
        assert depth == 25, f"expected queue depth 25, got {depth}"
        assert depth >= 21  # past the round-3 depth
        release.set()
        assert audit_module.shutdown_audit(timeout=10) is True
        assert _batch_row_count() == 26  # 1 in-flight + 25 queued
        assert _failures_total() == failures_before  # 0 lost, 0 counted
    finally:
        release.set()
        audit_module.shutdown_audit(timeout=10)
        metrics.reset()


# --- R3-I3: the audit row carries the auth-failure reason -------------------


def test_env_key_suspended_default_tenant_outcome_is_tenant_not_active(
    api_client,
):
    """The ``tenant_not_active`` reason is reachable only via the
    env-key path: a DB key is suspended along with its tenant (so it
    fails as ``key_not_active`` first), but an env key has no DB row
    to suspend — presenting it against a suspended default tenant is
    a 403 whose audit row says ``tenant_not_active``."""
    _bind_conftest_db()
    with TestingSessionLocal() as db:
        tenant = ensure_default_tenant(db)
        tenant.status = "suspended"
        db.add(tenant)
        db.commit()
        default_tenant_id = tenant.id

    response = _auth_with_key(SERVICE_API_KEY)
    assert response.status_code == 403
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 1
    assert rows[0]["tenant_id"] == default_tenant_id
    assert rows[0]["outcome"] == "tenant_not_active"


def test_auth_failure_reasons_are_distinguishable_from_the_row_alone(
    api_client,
):
    """R3-I3, end to end: a revoked key and an env key presented
    against a suspended tenant fail differently, and the audit rows
    alone — no security-log lookup — tell them apart. Neither row
    carries the generic ``failed``."""
    _bind_conftest_db()
    revoked_tenant = _make_tenant(slug="b9-revoked-co")
    revoked_key = _make_key(revoked_tenant["id"])
    revoke = client.post(
        f"/v1/admin/keys/{revoked_key['id']}/revoke", headers=ADMIN_HEADERS
    )
    assert revoke.status_code == 200, revoke.text

    with TestingSessionLocal() as db:
        default_tenant = ensure_default_tenant(db)
        default_tenant.status = "suspended"
        db.add(default_tenant)
        db.commit()
        default_tenant_id = default_tenant.id
    audit_module.flush_audit(timeout=5)

    assert _auth_with_key(revoked_key["api_key"]).status_code == 401
    assert _auth_with_key(SERVICE_API_KEY).status_code == 403
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 2
    by_tenant = {r["tenant_id"]: r["outcome"] for r in rows}
    assert by_tenant[revoked_tenant["id"]] == "key_not_active"
    assert by_tenant[default_tenant_id] == "tenant_not_active"
    assert "failed" not in by_tenant.values()


def test_auth_audit_row_never_carries_the_full_key(api_client):
    """The reason now lives in the row, so re-pin the secrecy half:
    no outcome, actor_id, or other row field ever carries the full
    presented key — only its prefix."""
    _bind_conftest_db()
    tenant = _make_tenant(slug="b9-noleak-co")
    created = _make_key(tenant["id"])
    plaintext = created["api_key"]
    revoke = client.post(
        f"/v1/admin/keys/{created['id']}/revoke", headers=ADMIN_HEADERS
    )
    assert revoke.status_code == 200, revoke.text
    audit_module.flush_audit(timeout=5)

    assert _auth_with_key(plaintext).status_code == 401
    assert audit_module.flush_audit(timeout=5) is True

    rows = _auth_verify_failed_rows()
    assert len(rows) == 1
    assert rows[0]["outcome"] == "key_not_active"
    assert rows[0]["actor_id"] == api_key_prefix(plaintext)
    assert plaintext not in str(rows[0].values())
