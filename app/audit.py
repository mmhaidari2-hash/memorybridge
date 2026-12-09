"""Append-only audit events. Never store tokens, keys, or memory content.

Audit writes are autonomous: they use a dedicated short-lived DB session so a
rollback of the caller's business transaction cannot erase security logs.

Q2 (hard test 1 Dec 2026): audit writes no longer run on the response path.
``record_audit`` used to open a second DB session synchronously, before the
response was returned. Under load every pool connection was held by request
sessions, so the audit write waited the full 30s pool timeout, failed, and
only logged an ERROR — every "successful" response took ~30s and shipped
with no audit row (56 rows lost in the sweep, 2.5% of successful ops).

Now ``record_audit`` only enqueues the event and returns; a single worker
thread writes rows in enqueue (FIFO) order from its own sessions, retrying
transient failures with backoff. The rows and fields written are unchanged.

Q2b (hard test round 2, 1 Dec 2026): the worker was a daemon thread, so a
SIGTERM with a non-empty queue killed it mid-flight — ~180 rows lost per
deploy/restart, UNCOUNTED (the failure counter never saw them, because the
process died before the retries could exhaust). The worker is now a
NON-daemon thread joined from the lifespan shutdown path
(``shutdown_audit``), which drains the queue within a bounded timeout and
counts + ERROR-logs anything still queued past the timeout. A
``threading._register_atexit`` backstop runs the same drain so a bare
``uvicorn``/test process that never goes through the lifespan still exits
cleanly instead of hanging on the non-daemon thread (plain
``atexit.register`` would be too late: it runs after ``threading`` has
already started joining non-daemon threads).

Q2c (hard test round 2): the worker did one fsync-bound commit per row
(round 2 measured ~25-62 rows/s on the live host; ~18 rows/s for 500 rows
against file-backed SQLite on a real disk — measured with the same
benchmark script before this change). It now batches: up to
``AUDIT_BATCH_MAX_SIZE`` pending events, or up to
``AUDIT_BATCH_LINGER_SECONDS`` of waiting for stragglers, are written in
ONE transaction, which removes one commit (one network round-trip + WAL
fsync on Postgres) per row. Same benchmark after batching: 500 rows in
0.36-0.40s on disk (~1,300 rows/s, ~70x) and 0.08s on tmpfs (~6,000
rows/s, ~5x); all 500 land exactly once, in FIFO order.

Deliberate trade-offs (read before changing this):
- Delivery is at-least-once *attempted*, not guaranteed. After the retries
  below are exhausted the row is dropped — but unlike before, the loss is
  counted in the ``memorybridge_audit_write_failures_total`` Prometheus
  counter as well as ERROR-logged, so it is visible instead of silent.
  A retry after an ambiguous commit failure could in principle write the
  row twice (AuditEvent has no dedup key); that is rarer and less harmful
  than silently losing the row. Batching does not change this: a failed
  batch retries as a whole, and a row that exhausts retries is counted
  exactly once.
- Ordering is FIFO per worker, so rows land in the order events were
  recorded — but under pool pressure a row may land seconds after the
  response that caused it. Readers must not assume an audit row exists
  the instant its response returns. Batching preserves FIFO: batches are
  taken from the queue in order and written in order by the single
  worker; rows inside one batch commit in queue order.
- Bounded grace wait: ``record_audit`` waits up to
  ``AUDIT_SYNC_GRACE_SECONDS`` for the worker to finish the write. In the
  common case the worker finishes in milliseconds, so the row is still
  present before the response returns (existing callers and tests rely on
  that). Under pool pressure the wait expires after the grace period and
  the response returns anyway — the row stays queued and the worker
  retries in the background. Worst case the response is delayed by the
  grace period (0.5s), never by the pool timeout. The batch linger
  (50ms) fits comfortably inside the grace period.
- Bounded queue (``AUDIT_QUEUE_MAXSIZE``): if the worker cannot keep up
  and the queue fills, the new event is dropped, counted and ERROR-logged
  rather than blocking the request thread or growing memory without bound.
- Hash chain (migration 0015): every row the worker writes carries
  ``prev_hash``/``event_hash`` forming a per-tenant (per-scope) SHA-256
  chain, so post-hoc tampering, deletion, or reordering of chained
  rows is detectable with ``verify_audit_chain``. Pre-0015 rows keep
  NULL hashes and verify as an unverified legacy prefix. See the
  chain block above ``_write_batch_once`` for the canonical form.
- Bounded shutdown drain: ``shutdown_audit`` stops the worker only after
  the queue is empty or ``AUDIT_SHUTDOWN_DRAIN_SECONDS`` have passed.
  Rows still queued past the timeout are removed from the queue, counted
  in the failure counter and ERROR-logged (never silently lost); a batch
  already in flight at the timeout is the worker's to finish or count —
  it aborts its retries once shutdown is signalled and counts its batch,
  so written + counted == enqueued still holds once the worker exits.
  New events arriving while the worker is gone are counted and logged
  instead of stranded in a queue nobody drains. After ``shutdown_audit``
  returns the subsystem re-arms itself (a later ``record_audit`` starts
  a fresh worker): in production the process exits right after lifespan
  shutdown, so the re-arm is unobservable there; it exists so tests and
  a dev server that outlive a shutdown keep working.
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app import database as db_module
from app.metrics import metrics
from app.models import AuditEvent, utc_now

logger = logging.getLogger("memorybridge.audit")

# Max events waiting for the worker. Sustained pool outages longer than
# this many events are a capacity incident, not a queue-sizing problem.
AUDIT_QUEUE_MAXSIZE = 10_000
# How long record_audit waits for the worker to finish before returning
# anyway (see module docstring). Small enough to never dominate a
# response, large enough for the fast path to complete in practice.
AUDIT_SYNC_GRACE_SECONDS = 0.5
# Retry schedule for transient write failures (e.g. pool exhaustion):
# attempt 1 immediately, then after 0.5s, 1s, 2s, 4s (5 attempts total).
AUDIT_RETRY_DELAYS_SECONDS = (0.5, 1.0, 2.0, 4.0)
# Q2c: max events written in a single transaction. 100 amortises the
# per-commit cost (network round-trip + WAL fsync on Postgres) without
# holding a transaction open long enough to matter; a full 10k queue
# drains in 100 commits.
AUDIT_BATCH_MAX_SIZE = 100
# Q2c: how long the worker waits, after taking the first pending event,
# for more events to arrive and fill the batch. 50ms keeps single-row
# latency far inside the 0.5s grace wait while still coalescing bursts
# (a burst that is already queued fills the batch immediately, with no
# linger delay at all).
AUDIT_BATCH_LINGER_SECONDS = 0.05
# Q2b: bounded shutdown drain. 25s fits inside uvicorn's default 30s
# graceful-shutdown window with 5s headroom for the server itself to
# exit, and at batched throughput it drains a full 10k queue many times
# over. It is a budget, not a target: the common case drains in
# milliseconds and shutdown returns immediately.
AUDIT_SHUTDOWN_DRAIN_SECONDS = 25.0

_audit_queue: "queue.Queue[tuple[dict, threading.Event]]" = queue.Queue(
    maxsize=AUDIT_QUEUE_MAXSIZE
)
_worker_lock = threading.Lock()
# The live worker (thread + its own stop event), or None. A stop event
# belongs to one worker incarnation: if a shutdown times out and the old
# worker is still alive (a "zombie"), it keeps its set event and drains
# until empty; a replacement worker gets a fresh event. Liveness is
# always checked via ``Thread.is_alive()`` so a dead zombie is replaced
# lazily by the next ``record_audit``.
_worker_thread: Optional[threading.Thread] = None
_worker_stop: Optional[threading.Event] = None
# False only in the brief window inside ``shutdown_audit`` after the
# worker is gone and before the subsystem re-arms: events arriving then
# are counted + logged, never stranded in an undrained queue.
_accepting = True


# --- Hash chain (migration 0015) -------------------------------------------
#
# Every audit row written from 0015 on carries prev_hash + event_hash,
# forming a PER-SCOPE chain where scope = tenant_id; NULL-tenant
# (system) rows chain under scope "__system__". The first chained row
# of a scope uses the genesis prev_hash "0"*64. Pre-0015 rows keep
# NULL hashes, are never retro-chained, and verification treats them
# as an unverified legacy prefix (present, but outside the chain).
#
# event_hash is the SHA-256 hex of the canonical UTF-8 string
#   prev_hash \n scope \n actor_type \n (actor_id or "") \n action \n
#   outcome \n (resource_type or "") \n (resource_id or "") \n
#   (request_id or "") \n created_at
# where created_at is rendered by format_chain_timestamp (ISO-8601
# with microseconds, exactly as stored). The writer assigns
# created_at itself, strictly increasing per scope, so chain order
# (created_at, id) is unambiguous even inside one batch.
#
# The single worker thread is the only production writer; there is no
# synchronous fallback write path (record_audit only enqueues). The
# chain lock serializes hash assignment + insert anyway, so a direct
# _write_batch_once caller can never interleave hashes with the
# worker. Chain heads are reloaded from the DB at worker start and
# refreshed per batch, so a restart (or a test DB reset) continues
# the chain from the stored head instead of stale memory.
GENESIS_HASH = "0" * 64
SYSTEM_SCOPE = "__system__"

_chain_lock = threading.Lock()
# scope -> (event_hash, created_at) of the last chained row written.
_chain_state: dict[str, tuple[str, datetime]] = {}


def _audit_scope(tenant_id: Optional[str]) -> str:
    """Chain scope for a tenant_id: the tenant, or "__system__"."""
    return tenant_id if tenant_id else SYSTEM_SCOPE


def format_chain_timestamp(value: datetime) -> str:
    """Canonical created_at rendering for the hash chain.

    ISO-8601 with microseconds over the stored naive-UTC value. A
    tz-aware value is first converted to UTC and made naive, matching
    what the DateTime columns store. Writer and verifier share this
    one helper so the hashed string is byte-identical on both sides.
    """
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.isoformat(timespec="microseconds")


def compute_event_hash(
    *,
    prev_hash: str,
    scope: str,
    actor_type: str,
    actor_id: Optional[str],
    action: str,
    outcome: str,
    resource_type: Optional[str],
    resource_id: Optional[str],
    request_id: Optional[str],
    created_at: datetime,
) -> str:
    """SHA-256 hex over the canonical chain string (see block above)."""
    canonical = "\n".join(
        [
            prev_hash,
            scope,
            actor_type,
            actor_id or "",
            action,
            outcome,
            resource_type or "",
            resource_id or "",
            request_id or "",
            format_chain_timestamp(created_at),
        ]
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _scope_filter(scope: str):
    """SQLAlchemy filter selecting the rows of one chain scope."""
    if scope == SYSTEM_SCOPE:
        return or_(
            AuditEvent.tenant_id.is_(None),
            AuditEvent.tenant_id == SYSTEM_SCOPE,
        )
    return AuditEvent.tenant_id == scope


def _load_chain_head(db, scope: str) -> Optional[tuple[str, datetime]]:
    """(event_hash, created_at) of the scope's latest chained row."""
    row = (
        db.query(AuditEvent)
        .filter(_scope_filter(scope), AuditEvent.event_hash.isnot(None))
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
        .first()
    )
    if row is None:
        return None
    return (row.event_hash, row.created_at)


def _refresh_chain_state(db, scopes: list[str]) -> bool:
    """Reload chain heads for ``scopes`` from the DB into memory.

    Returns True when the reload ran against a real session. A
    session stand-in without a query interface (unit-test fakes)
    returns False and the in-memory heads stay authoritative; real
    DB errors propagate so the batch retry logic sees them. A scope
    with no chained rows in the DB resets to genesis — that is what
    makes a DB reset or a fresh database chain correctly.
    """
    try:
        heads = {scope: _load_chain_head(db, scope) for scope in scopes}
    except AttributeError:
        return False
    for scope, head in heads.items():
        if head is None:
            _chain_state.pop(scope, None)
        else:
            _chain_state[scope] = head
    return True


def _load_all_chain_heads() -> None:
    """Best-effort chain-head load at worker start (restart recovery)."""
    try:
        db = db_module.create_session()
        try:
            with _chain_lock:
                _refresh_chain_state(db, audit_chain_scopes(db))
        finally:
            db.close()
    except Exception:
        # Per-batch refresh repairs this on the first write; a failed
        # start load (e.g. tables not created yet) must not kill the
        # worker before it can drain.
        logger.warning("audit_chain_head_load_failed", exc_info=True)


def _next_chain_created_at(
    scope: str, supplied: Optional[datetime], local_state: dict
) -> datetime:
    """The created_at to store (and hash) for the next row of a scope.

    A caller-supplied value is honoured as-is (no production caller
    supplies one). Otherwise the writer assigns utc_now(), bumped to
    stay strictly greater than the scope's previous chained row so
    (created_at, id) ordering always matches insertion order.
    """
    if supplied is not None:
        return supplied
    now = utc_now()
    head = local_state.get(scope)
    if head is not None and now <= head[1]:
        now = head[1] + timedelta(microseconds=1)
    return now


def _write_batch_once(payloads: list[dict]) -> None:
    """Write a batch of audit rows in ONE transaction (autonomous write).

    Hashes are assigned sequentially in batch (insertion) order under
    the chain lock, so the stored chain order is well-defined even if
    a direct caller races the worker thread. Payload dicts are never
    mutated: a retry recomputes hashes from the then-current DB head,
    so an ambiguous commit that actually landed chains its duplicates
    instead of forking the chain.
    """
    with _chain_lock:
        audit_db = db_module.create_session()
        try:
            scopes = sorted(
                {_audit_scope(p.get("tenant_id")) for p in payloads}
            )
            _refresh_chain_state(audit_db, scopes)
            local_state = dict(_chain_state)
            events = []
            for payload in payloads:
                scope = _audit_scope(payload.get("tenant_id"))
                created_at = _next_chain_created_at(
                    scope, payload.get("created_at"), local_state
                )
                prev_hash = (
                    local_state[scope][0] if scope in local_state else GENESIS_HASH
                )
                event_hash = compute_event_hash(
                    prev_hash=prev_hash,
                    scope=scope,
                    actor_type=payload["actor_type"],
                    actor_id=payload.get("actor_id"),
                    action=payload["action"],
                    outcome=payload["outcome"],
                    resource_type=payload.get("resource_type"),
                    resource_id=payload.get("resource_id"),
                    request_id=payload.get("request_id"),
                    created_at=created_at,
                )
                kwargs = dict(payload)
                kwargs["created_at"] = created_at
                kwargs["prev_hash"] = prev_hash
                kwargs["event_hash"] = event_hash
                events.append(AuditEvent(**kwargs))
                local_state[scope] = (event_hash, created_at)
            for event in events:
                audit_db.add(event)
            audit_db.commit()
            _chain_state.update(
                {scope: local_state[scope] for scope in scopes}
            )
        except Exception:
            audit_db.rollback()
            raise
        finally:
            audit_db.close()


def audit_chain_scopes(db: Session) -> list[str]:
    """Every chain scope present in audit_events, sorted.

    One scope per distinct non-NULL tenant_id, plus "__system__" when
    NULL-tenant rows exist (a literal "__system__" tenant_id already
    appears as its own scope and selects the same rows).
    """
    tenant_ids = [
        row[0]
        for row in db.query(AuditEvent.tenant_id).distinct().all()
        if row[0]
    ]
    scopes = sorted(set(tenant_ids))
    has_system_rows = (
        db.query(AuditEvent.id)
        .filter(AuditEvent.tenant_id.is_(None))
        .first()
        is not None
    )
    if has_system_rows and SYSTEM_SCOPE not in scopes:
        scopes.append(SYSTEM_SCOPE)
    return scopes


def verify_audit_chain(
    db: Session, scope: str
) -> tuple[bool, Optional[str], int]:
    """Verify one scope's hash chain against the stored rows.

    Returns ``(ok, first_bad_id, checked)``: ``ok`` is True when every
    chained row links and hashes correctly; ``first_bad_id`` is the
    id (a UUID string — audit_events.id is not an integer) of the
    first row that fails, or None; ``checked`` counts the chained
    rows verified successfully before any failure.

    Rows are replayed in (created_at, id) order — the writer keeps
    created_at strictly increasing per scope, so this is insertion
    order. NULL-hash rows before the first chained row are the
    pre-0015 legacy prefix: present but unverified, skipped without
    failing. A NULL-hash row after the chain has started, a
    prev_hash that does not link to the previous row's event_hash
    (deletion/reordering), or a recomputed hash that differs from
    the stored event_hash (field tampering) all fail at that row.
    """
    scope = _audit_scope(scope)
    rows = (
        db.query(AuditEvent)
        .filter(_scope_filter(scope))
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        .all()
    )
    prev_hash = GENESIS_HASH
    checked = 0
    chain_started = False
    for row in rows:
        if row.event_hash is None:
            if chain_started:
                return (False, row.id, checked)
            continue  # legacy prefix: present, outside the chain
        chain_started = True
        if row.prev_hash != prev_hash:
            return (False, row.id, checked)
        expected = compute_event_hash(
            prev_hash=prev_hash,
            scope=scope,
            actor_type=row.actor_type,
            actor_id=row.actor_id,
            action=row.action,
            outcome=row.outcome,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            request_id=row.request_id,
            created_at=row.created_at,
        )
        if expected != row.event_hash:
            return (False, row.id, checked)
        prev_hash = row.event_hash
        checked += 1
    return (True, None, checked)


def _count_failures(payloads: list[dict], reason: str) -> None:
    """Count each row in ``payloads`` once as permanently lost, and log it.

    One log line per batch (not per row) keeps a 100-row loss readable;
    the counter carries the exact count.
    """
    metrics.incr("memorybridge_audit_write_failures_total", len(payloads))
    first = payloads[0] if payloads else {}
    logger.error(
        "audit_write_failed count=%s reason=%s tenant_id=%s action=%s outcome=%s",
        len(payloads),
        reason,
        first.get("tenant_id"),
        first.get("action"),
        first.get("outcome"),
    )


def _finish_batch(
    batch: list[tuple[dict, threading.Event]], *, written: bool
) -> None:
    """Unblock every ``record_audit`` waiter for this batch.

    Called after the batch is written or permanently dropped; the caller
    has already counted any losses. Marks each item done for
    ``flush_audit`` as well.
    """
    for _payload, done in batch:
        done.set()
        try:
            _audit_queue.task_done()
        except ValueError:
            # Already marked done (defensive double-finish in the
            # worker's error path) — never let this kill the worker.
            pass
    if written:
        for payload, _done in batch:
            logger.info(
                "audit action=%s outcome=%s tenant_id=%s actor_type=%s resource_type=%s request_id=%s",
                payload.get("action"),
                payload.get("outcome"),
                payload.get("tenant_id"),
                payload.get("actor_type"),
                payload.get("resource_type"),
                payload.get("request_id"),
            )


def _write_batch_with_retries(
    batch: list[tuple[dict, threading.Event]], stop: threading.Event
) -> None:
    """Write one batch, retrying transient failures with backoff.

    Retry/backoff and failure-counting semantics are per row: a failed
    batch retries as a whole; a row that exhausts retries is counted
    exactly once. If shutdown is signalled mid-backoff the retries stop
    (the drain budget wins over another retry) and the batch is counted.
    """
    payloads = [payload for payload, _done in batch]
    attempts = 0
    while True:
        attempts += 1
        try:
            _write_batch_once(payloads)
            _finish_batch(batch, written=True)
            return
        except Exception:
            if attempts > len(AUDIT_RETRY_DELAYS_SECONDS):
                logger.exception(
                    "audit_write_failed count=%s attempts=%s",
                    len(payloads),
                    attempts,
                )
                _count_failures(payloads, reason="retry_exhausted")
                _finish_batch(batch, written=False)
                return
            logger.warning(
                "audit_write_retry count=%s tenant_id=%s action=%s outcome=%s attempt=%s",
                len(payloads),
                payloads[0].get("tenant_id"),
                payloads[0].get("action"),
                payloads[0].get("outcome"),
                attempts,
            )
            # Wait on the stop event, not time.sleep, so a shutdown
            # interrupts the backoff immediately instead of sleeping
            # through the drain budget.
            if stop.wait(AUDIT_RETRY_DELAYS_SECONDS[attempts - 1]):
                _count_failures(payloads, reason="shutdown_during_retry")
                _finish_batch(batch, written=False)
                return


def _collect_batch(
    first: tuple[dict, threading.Event], stop: threading.Event
) -> list[tuple[dict, threading.Event]]:
    """Collect up to ``AUDIT_BATCH_MAX_SIZE`` events for one commit.

    Takes whatever is already queued immediately, then waits at most
    ``AUDIT_BATCH_LINGER_SECONDS`` for stragglers. Preserves FIFO order:
    items leave the queue in enqueue order and are written in that order.
    """
    batch = [first]
    deadline = time.monotonic() + AUDIT_BATCH_LINGER_SECONDS
    while len(batch) < AUDIT_BATCH_MAX_SIZE:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            batch.append(_audit_queue.get(timeout=remaining))
        except queue.Empty:
            break
    return batch


def _audit_worker(stop: threading.Event) -> None:
    """Single worker: drain the queue in FIFO batches until stopped.

    Exits when ``stop`` is set AND the queue is empty, so a shutdown
    drain finishes in-flight batches instead of killing the thread
    mid-write. Runs as a NON-daemon thread: interpreter exit cannot kill
    it mid-commit; ``shutdown_audit`` (and the ``atexit`` backstop) join
    it within the drain budget.
    """
    # Restart recovery: continue each scope's chain from its stored
    # head, not from whatever a previous worker incarnation held.
    _load_all_chain_heads()
    while True:
        try:
            first = _audit_queue.get(timeout=0.05)
        except queue.Empty:
            if stop.is_set():
                return
            continue
        batch = _collect_batch(first, stop)
        try:
            _write_batch_with_retries(batch, stop)
        except Exception:
            # Defensive: the worker must never die with a batch
            # uncounted. Retries already handled expected DB failures
            # inside _write_batch_with_retries; anything escaping here
            # is a bug, so count the batch and keep draining.
            logger.exception(
                "audit_worker_error count=%s", len(batch)
            )
            _count_failures(
                [payload for payload, _done in batch],
                reason="worker_error",
            )
            _finish_batch(batch, written=False)


def _ensure_worker() -> None:
    global _worker_thread, _worker_stop
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=_audit_worker, args=(stop,), name="audit-writer", daemon=False
        )
        thread.start()
        _worker_thread = thread
        _worker_stop = stop


def _drop_queued_events(reason: str) -> int:
    """Remove every event still in the queue, counting each as lost.

    Used by ``shutdown_audit`` when the drain budget is exhausted: the
    rows are gone, but the loss is counted + logged, never silent.
    Each item is marked done so ``flush_audit`` cannot hang on it.
    """
    count = 0
    payloads: list[dict] = []
    while True:
        try:
            payload, done = _audit_queue.get_nowait()
        except queue.Empty:
            break
        payloads.append(payload)
        done.set()
        _audit_queue.task_done()
        count += 1
    if payloads:
        _count_failures(payloads, reason=reason)
    return count


def shutdown_audit(timeout: Optional[float] = None) -> bool:
    """Drain the audit queue for process shutdown (Q2b).

    Signals the worker to stop after the queue empties, then joins it
    within ``timeout`` (default ``AUDIT_SHUTDOWN_DRAIN_SECONDS``).
    Events that arrive during the drain are still written — the worker
    keeps draining until the queue is empty. Returns True if the worker
    exited and the queue is empty; False if the budget ran out, in which
    case the rows still queued are counted in
    ``memorybridge_audit_write_failures_total`` and ERROR-logged.

    Safe to call when no worker ever started, and safe to call twice.
    After it returns the subsystem re-arms (a later ``record_audit``
    starts a fresh worker); in production the process exits right after
    lifespan shutdown, so the re-arm is unobservable there.
    """
    global _worker_thread, _worker_stop, _accepting
    if timeout is None:
        timeout = AUDIT_SHUTDOWN_DRAIN_SECONDS
    with _worker_lock:
        thread = _worker_thread
        stop = _worker_stop
    if thread is not None and thread.is_alive() and stop is not None:
        stop.set()
        thread.join(timeout=timeout)
        joined = not thread.is_alive()
    else:
        joined = True
    # The worker is gone (or abandoned after the timeout): stop
    # accepting so new events are counted, not stranded in a queue
    # nobody drains. The window is brief — the subsystem re-arms below.
    with _worker_lock:
        _accepting = False
    try:
        leftover = _drop_queued_events(reason="shutdown_timeout")
    finally:
        with _worker_lock:
            _accepting = True
            # Only clear the slot if the worker really exited; a zombie
            # keeps its slot until it dies, so no second worker starts
            # while it is still draining.
            if thread is None or not thread.is_alive():
                _worker_thread = None
                _worker_stop = None
    if leftover:
        logger.error(
            "audit_shutdown_dropped count=%s joined=%s",
            leftover,
            joined,
        )
    return joined and leftover == 0


def _shutdown_at_exit() -> None:
    """Threading-shutdown backstop: never let the non-daemon worker hang
    a bare process exit (dev server / test runs that never go through
    the lifespan). Never raises."""
    try:
        shutdown_audit()
    except Exception:
        logger.exception("audit_shutdown_at_exit_failed")


# Registered with threading._register_atexit, NOT atexit.register: plain
# atexit callbacks run AFTER threading._shutdown() has started joining
# non-daemon threads, so an atexit handler can never stop this worker —
# the interpreter would hang in _shutdown() first (observed in the
# test suite: the process blocked forever with the worker still in
# queue.get). _register_atexit callbacks run just before the join.
threading._register_atexit(_shutdown_at_exit)


def flush_audit(timeout: Optional[float] = None) -> bool:
    """Block until every enqueued audit event has been written (or dropped).

    Test/support helper: lets a caller wait for the background worker to
    catch up instead of guessing. Returns True if the queue drained within
    ``timeout`` seconds (or immediately if it was already empty), False on
    timeout. ``timeout=None`` waits indefinitely.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    while _audit_queue.unfinished_tasks:
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            return False
        time.sleep(min(0.01, remaining) if remaining is not None else 0.01)
    return True


def audit_queue_depth() -> int:
    """Current number of audit events waiting for the worker.

    Backs the ``memorybridge_audit_queue_depth`` Prometheus gauge so a
    backlog is visible in ``/metrics`` instead of only in the logs.
    """
    return _audit_queue.qsize()


# Prometheus gauge for the live queue depth (registered here, not in
# metrics.py, so metrics.py never imports the audit module back).
metrics.register_gauge(
    "memorybridge_audit_queue_depth",
    audit_queue_depth,
    "Audit events waiting for the background writer.",
)


def record_audit(
    db: Session | None = None,
    *,
    tenant_id: str,
    actor_type: str,
    actor_id: Optional[str],
    action: str,
    outcome: str,
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    request_id: Optional[str] = None,
) -> None:
    """Enqueue an audit row for the background writer and return.

    ``db`` is accepted for call-site compatibility but is intentionally unused
    for the write path — audits must survive caller rollbacks.

    Same rows, same fields as before; only the timing changed (see module
    docstring). The call waits at most ``AUDIT_SYNC_GRACE_SECONDS`` for the
    write to land, then returns whether or not it has landed yet.
    """
    del db  # autonomous write; ignore caller's session
    with _worker_lock:
        if not _accepting:
            # Shutdown is in progress and the worker is gone: count the
            # loss rather than stranding the event in an undrained queue.
            metrics.incr("memorybridge_audit_write_failures_total")
            logger.error(
                "audit_write_failed tenant_id=%s action=%s outcome=%s reason=shutdown",
                tenant_id,
                action,
                outcome,
            )
            return
    payload = {
        "tenant_id": tenant_id,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "outcome": outcome,
        "request_id": request_id,
    }
    _ensure_worker()
    done = threading.Event()
    try:
        _audit_queue.put_nowait((payload, done))
    except queue.Full:
        # Bounded queue: drop rather than block the response path or grow
        # memory without bound. Counted + logged so the loss is visible.
        metrics.incr("memorybridge_audit_write_failures_total")
        logger.error(
            "audit_write_failed tenant_id=%s action=%s outcome=%s reason=queue_full",
            tenant_id,
            action,
            outcome,
        )
        return
    done.wait(timeout=AUDIT_SYNC_GRACE_SECONDS)
