"""Bounded in-flight guard — fail fast end-to-end (Q5, hard test round 2).

Round 2 found that the Q3 pool-timeout 503 was fast on paper only: at
c=500 a 503 took ~36s end-to-end (server-log p50 36.2s) because the
request waited ~33s in uvicorn's 40-thread sync threadpool BEFORE the
handler started, so ``pool_timeout=3s`` never got a chance. A client with
a 10-30s timeout still saw a client timeout, not a 503.

This module closes that queue. It is a pure-ASGI middleware, so it runs
in the event loop BEFORE any sync endpoint is dispatched to the
threadpool. A bounded ``asyncio.Semaphore`` admits at most
``MAX_IN_FLIGHT_REQUESTS`` requests at once; anything beyond that is
rejected immediately with the same 503 + ``Retry-After`` shape as the Q3
pool-timeout handler, without ever entering the threadpool.

Bound (60): the DB pool is 20/20/3s (Q1) and uvicorn's threadpool is 40
threads, so 60 = 40 threadpool slots + one pool-size worth of slack
(3x pool size). Round 2 proved c=50 clean end-to-end (0 errors, incl. a
5-minute sustained run), so the bound must admit a full c=50 burst
untouched — 60 does. At the same time it caps the queue ahead of the
threadpool at 20 requests, so the worst case for an admitted request is
bounded by a handful of handler durations plus the 3s pool checkout,
instead of ~33s of threadpool queueing.

The guard never WAITS on the semaphore: if no permit is free the request
is rejected at once. That also means the semaphore never has waiters, so
the ``locked()`` check followed by ``acquire()`` is atomic in the event
loop (no await point between them while a permit is free).

The permit is released when the response is SENT (the final body chunk
passes through ``send``), not when the downstream app returns. Measured
during Q5 load testing: after the final body chunk is handed to uvicorn,
``await self.app()`` takes another ~400-1000ms to return under sustained
load — the three BaseHTTPMiddlewares' task-group/stream teardown — and
holding permits through that lag inflates effective in-flight by ~15 and
rejects requests at c=50 even though the bound is 60. Releasing on send
keeps the effective bound exact (verified: instant bursts admit exactly
60, sustained c=50 is clean). A ``finally`` with a release-once flag is
the safety net for requests that never send a body (exceptions,
disconnects).

Health/readiness/metrics bypass the guard: a saturated server must still
answer ``/health``, ``/ready`` and ``/metrics``. The middleware is
registered OUTERMOST in main.py (last ``add_middleware`` call), so a
rejected 503 is sent straight to uvicorn without passing through the
three BaseHTTPMiddlewares — each of those hops is a task-group +
rendezvous-stream round-trip, and under a 500-way burst they dominate
the rejection latency (A/B, local raw-socket probe: innermost 503 p50
1.81s at c=500 vs outermost 0.18s). Accepted tradeoffs of outermost: a
guard 503 carries no security headers and no request-log line (it IS
counted in ``memorybridge_concurrency_rejected_total``), and a CORS
preflight can itself 503 under saturation.

Deliberately NOT set: ``uvicorn --limit-concurrency`` counts raw
connections including health checks and answers with uvicorn's bare 503
(no ``Retry-After``); ``--backlog`` reduction turns excess load into
silent TCP drops (the no-response failure mode Q6 nearly eliminated).
The in-app guard gives a shaped, retryable 503 and exempts health, so
the flags would add risk, not value. ``railway.json`` and the Dockerfile
CMD therefore stay as the plain ``uvicorn main:app`` invocation.

Rejections are counted with the existing ``metrics.incr`` helper under
the counter ``memorybridge_concurrency_rejected_total`` (no changes to
``app/metrics.py`` — that file belongs to another piece).
"""

from __future__ import annotations

import asyncio
import logging
import os

from app.metrics import metrics

logger = logging.getLogger("memorybridge.concurrency")

# Requests admitted concurrently. Env-overridable for load-test tuning
# without a code change; the default is the documented bound above.
MAX_IN_FLIGHT_REQUESTS = int(os.environ.get("MEMORYBRIDGE_MAX_IN_FLIGHT", "60"))

# Paths that bypass the guard. Exact paths only (trailing slash ignored).
_BYPASS_PATHS = frozenset({"/health", "/ready", "/metrics"})

# Same body as the Q3 pool-timeout 503 in main.py, so clients cannot tell
# the two fail-fast paths apart.
_OVERLOADED_DETAIL = "Service temporarily overloaded; please retry shortly."

_semaphore = asyncio.Semaphore(MAX_IN_FLIGHT_REQUESTS)


class ConcurrencyLimitMiddleware:
    """Pure-ASGI in-flight guard; rejects past the bound with a fast 503."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "").rstrip("/") or "/"
        if path in _BYPASS_PATHS:
            await self.app(scope, receive, send)
            return

        # Non-blocking acquire: never queue in the event loop, never wait
        # for a threadpool slot. See the module docstring for why the
        # locked() -> acquire() pair is atomic here.
        if _semaphore.locked():
            metrics.incr("memorybridge_concurrency_rejected_total")
            logger.debug("concurrency_rejected path=%s", scope.get("path"))
            # Imported lazily: app.database requires DATABASE_URL at import
            # time, and this module must stay importable without it.
            from app.database import POOL_TIMEOUT_SECONDS

            response = _overloaded_response(POOL_TIMEOUT_SECONDS)
            await response(scope, receive, send)
            return

        await _semaphore.acquire()
        released = False

        def release_once() -> None:
            nonlocal released
            if not released:
                released = True
                _semaphore.release()

        async def send_and_release(message):
            # Release the permit once the final body chunk is handed to
            # uvicorn: the request no longer occupies a thread or a DB
            # connection past this point, and waiting for the downstream
            # app to fully unwind would hold the permit ~0.4-1s longer
            # (BaseHTTPMiddleware teardown — see the module docstring).
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                release_once()

        try:
            await self.app(scope, receive, send_and_release)
        finally:
            # Safety net: requests that never send a body (exceptions,
            # client disconnects) still give the permit back.
            release_once()


def _overloaded_response(retry_after_seconds: int):
    from starlette.responses import JSONResponse

    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(retry_after_seconds)},
        content={"detail": _OVERLOADED_DETAIL},
    )
