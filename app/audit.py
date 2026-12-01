"""Append-only audit events. Never store tokens, keys, or memory content.

Audit writes are autonomous: they use a dedicated short-lived DB session so a
rollback of the caller's business transaction cannot erase security logs.

Q2 (hard test 1 Dec 2026): audit writes no longer run on the response path.
``record_audit`` used to open a second DB session synchronously, before the
response was returned. Under load every pool connection was held by request
sessions, so the audit write waited the full 30s pool timeout, failed, and
only logged an ERROR — every "successful" response took ~30s and shipped
with no audit row (56 rows lost in the sweep, 2.5% of successful ops).

Now ``record_audit`` only enqueues the event and returns; a single daemon
worker thread writes rows in enqueue (FIFO) order from its own sessions,
retrying transient failures with backoff. The rows and fields written are
unchanged.

Deliberate trade-offs (read before changing this):
- Delivery is at-least-once *attempted*, not guaranteed. After the retries
  below are exhausted the row is dropped — but unlike before, the loss is
  counted in the ``memorybridge_audit_write_failures_total`` Prometheus
  counter as well as ERROR-logged, so it is visible instead of silent.
  A retry after an ambiguous commit failure could in principle write the
  row twice (AuditEvent has no dedup key); that is rarer and less harmful
  than silently losing the row.
- Ordering is FIFO per worker, so rows land in the order events were
  recorded — but under pool pressure a row may land seconds after the
  response that caused it. Readers must not assume an audit row exists
  the instant its response returns.
- Bounded grace wait: ``record_audit`` waits up to
  ``AUDIT_SYNC_GRACE_SECONDS`` for the worker to finish the write. In the
  common case the worker finishes in milliseconds, so the row is still
  present before the response returns (existing callers and tests rely on
  that). Under pool pressure the wait expires after the grace period and
  the response returns anyway — the row stays queued and the worker
  retries in the background. Worst case the response is delayed by the
  grace period (0.5s), never by the pool timeout.
- Bounded queue (``AUDIT_QUEUE_MAXSIZE``): if the worker cannot keep up
  and the queue fills, the new event is dropped, counted and ERROR-logged
  rather than blocking the request thread or growing memory without bound.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Optional

from sqlalchemy.orm import Session

from app import database as db_module
from app.metrics import metrics
from app.models import AuditEvent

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

_audit_queue: "queue.Queue[tuple[dict, threading.Event]]" = queue.Queue(
    maxsize=AUDIT_QUEUE_MAXSIZE
)
_worker_lock = threading.Lock()
_worker_started = False


def _write_event_once(payload: dict) -> None:
    """Write one audit row in an isolated transaction (autonomous write)."""
    audit_db = db_module.create_session()
    try:
        audit_db.add(AuditEvent(**payload))
        audit_db.commit()
    except Exception:
        audit_db.rollback()
        raise
    finally:
        audit_db.close()


def _audit_worker() -> None:
    while True:
        payload, done = _audit_queue.get()
        try:
            attempts = 0
            written = False
            while True:
                attempts += 1
                try:
                    _write_event_once(payload)
                    written = True
                    break
                except Exception:
                    if attempts > len(AUDIT_RETRY_DELAYS_SECONDS):
                        logger.exception(
                            "audit_write_failed tenant_id=%s action=%s outcome=%s attempts=%s",
                            payload.get("tenant_id"),
                            payload.get("action"),
                            payload.get("outcome"),
                            attempts,
                        )
                        metrics.incr("memorybridge_audit_write_failures_total")
                        break
                    logger.warning(
                        "audit_write_retry tenant_id=%s action=%s outcome=%s attempt=%s",
                        payload.get("tenant_id"),
                        payload.get("action"),
                        payload.get("outcome"),
                        attempts,
                    )
                    time.sleep(AUDIT_RETRY_DELAYS_SECONDS[attempts - 1])
            if written:
                logger.info(
                    "audit action=%s outcome=%s tenant_id=%s actor_type=%s resource_type=%s request_id=%s",
                    payload.get("action"),
                    payload.get("outcome"),
                    payload.get("tenant_id"),
                    payload.get("actor_type"),
                    payload.get("resource_type"),
                    payload.get("request_id"),
                )
        finally:
            done.set()
            _audit_queue.task_done()


def _ensure_worker() -> None:
    global _worker_started
    if _worker_started:
        return
    with _worker_lock:
        if _worker_started:
            return
        threading.Thread(
            target=_audit_worker, name="audit-writer", daemon=True
        ).start()
        _worker_started = True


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
