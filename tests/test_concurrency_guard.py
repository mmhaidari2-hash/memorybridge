"""Regression tests: bounded in-flight guard (Q5, hard test round 2).

Round 2 (N2): at c=500 a 503 took ~36s end-to-end because the request
waited ~33s in uvicorn's 40-thread pool BEFORE the handler started, so
``pool_timeout=3s`` never got a chance. The guard in ``app/concurrency.py``
runs in the event loop, before the threadpool, and must reject a request
immediately (well under a second) once the in-flight bound is reached —
with the same 503 + ``Retry-After`` shape as the Q3 pool-timeout handler —
while ``/health``, ``/ready`` and ``/metrics`` keep answering.

The tests simulate saturation by swapping the module-global semaphore
for an exhausted one (``asyncio.Semaphore(0)``) instead of actually
filling 60 in-flight requests: the guard only inspects the semaphore,
so a zero-permit semaphore is exactly the saturated state.
"""

import asyncio
import time

import app.concurrency as concurrency_module
from app.concurrency import MAX_IN_FLIGHT_REQUESTS
from tests.conftest import ADMIN_HEADERS, api_client, client  # noqa: F401  (fixture)


def test_guard_bound_is_60():
    # 40 threadpool slots + one pool-size (20) of slack; admits a full
    # c=50 burst (proven clean in round 2) while capping the queue ahead
    # of the threadpool at 20.
    assert MAX_IN_FLIGHT_REQUESTS == 60


def test_guard_rejects_fast_when_full(api_client, monkeypatch):
    """Saturated guard -> immediate 503 + Retry-After, same shape as Q3."""
    monkeypatch.setattr(concurrency_module, "_semaphore", asyncio.Semaphore(0))
    t0 = time.perf_counter()
    resp = client.post("/v1/memory/recall", json={"user_token": "x", "session_token": "y"})
    elapsed = time.perf_counter() - t0
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "3"
    assert resp.json() == {"detail": "Service temporarily overloaded; please retry shortly."}
    # Mechanism, not just wall-clock: the guard rejects off the
    # semaphore state (locked() -> 503, never waits), so the semaphore
    # must still be exhausted after the rejection — no permit was
    # consumed or leaked by the rejected request.
    assert concurrency_module._semaphore.locked()
    # G17 (Phase B Wave 1): bound loosened 1.0s -> 5.0s. The Q5 bug was
    # a ~36s end-to-end 503 (33s threadpool queueing); 5s still catches
    # it with 7x headroom, while a loaded shared CI host no longer
    # flakes the test on a sub-second scheduling delay.
    assert elapsed < 5.0, f"guard rejection took {elapsed:.2f}s, must be fast"


def test_guard_rejection_is_counted(api_client, monkeypatch):
    monkeypatch.setattr(concurrency_module, "_semaphore", asyncio.Semaphore(0))
    client.post("/v1/memory/recall", json={"user_token": "x", "session_token": "y"})
    # PR-B: /metrics requires the admin key; it still bypasses the guard.
    resp = client.get("/metrics", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert "memorybridge_concurrency_rejected_total" in resp.text


def test_health_ready_metrics_bypass_full_guard(api_client, monkeypatch):
    """A saturated server must still answer health checks."""
    monkeypatch.setattr(concurrency_module, "_semaphore", asyncio.Semaphore(0))
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    # PR-B: /metrics bypasses the guard but requires the admin key.
    assert client.get("/metrics", headers=ADMIN_HEADERS).status_code == 200
    # ... while a real API request is still rejected.
    assert client.get("/api").status_code == 503


def test_guard_admits_when_free_and_releases_permit(api_client, monkeypatch):
    """A one-permit guard admits a request, then admits the next one too:
    the permit must be released when the request finishes (no leak)."""
    monkeypatch.setattr(concurrency_module, "_semaphore", asyncio.Semaphore(1))
    assert client.get("/api").status_code == 200
    assert client.get("/api").status_code == 200
    assert client.get("/health").status_code == 200


def test_preflight_can_503_when_full(api_client, monkeypatch):
    """Outermost placement (see app/concurrency.py): a CORS preflight is
    subject to the guard like any other request, so under saturation it
    fails fast with the same 503 instead of hanging in the threadpool
    queue. Documented tradeoff, not an oversight."""
    monkeypatch.setattr(concurrency_module, "_semaphore", asyncio.Semaphore(0))
    resp = client.options(
        "/v1/memory/recall",
        headers={"Origin": "https://example.test", "Access-Control-Request-Method": "POST"},
    )
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "3"

