"""Failed-authentication rate limiting (S3, hard-test round 2 F3).

Problem (piece3-security-r2.md §1): ``verify_service_api_key`` only
reached ``rate_limiter.check()`` AFTER a key verified, so invalid keys
401'd first and never consumed any bucket. 120 bad keys → 120×401,
0×429, each attempt costing two hashes + a DB ``IN`` lookup: unlimited
leaked-key testing at full speed and a free DB-query DoS path.

Fix: a small failed-auth bucket (~20 failures/min per client IP),
checked BEFORE any key hashing or DB lookup, with logging. Only
failures consume the bucket; successful authentications never do.

Design (see PIECE.md for the full reasoning):

* Two-phase API on purpose. ``check(ip)`` is a PEEK: it raises 429
  when the bucket is already full but records nothing, so a request
  that passes the check costs nothing unless it then fails, and a
  successful authentication never consumes the bucket. ``record(ip)``
  appends one failure and is called only on auth-failure paths.
  With limit N, the first N failures in a window still do the lookup
  and return 401; the (N+1)-th and later attempts are rejected with
  429 before any hashing or lookup.
* Bucket key is the client IP alone (NOT IP + key hash): a per-(IP,key)
  bucket would let an attacker rotate keys to evade it. Trade-off: an
  IP shared behind NAT/a proxy collapses many users into one bucket,
  so a valid key from an IP whose failure bucket is full is also 429'd
  for the rest of the window. That is the documented, fail2ban-style
  collateral of a per-IP bucket; the window is short (60s) and only
  failures count toward it.
* Client IP: Railway's edge is the single trusted proxy in front of
  the app. Its Envoy PREPENDS the real client IP as the leftmost
  ``X-Forwarded-For`` entry and appends its own rotating edge hop, and
  strips client-forged entries (Railway support answer + an
  independent prod probe: forged XFF/X-Real-IP arrive overwritten,
  real client leftmost / in X-Real-IP). So: leftmost XFF entry first,
  then ``X-Real-IP`` (edge-overwritten too, but reported unreliable
  when Railway's CDN layer is active), then ``request.client.host``
  (the proxy itself — useless for bucketing, last resort only).
  This trust holds ONLY while Railway's edge is the last hop before
  the app. If the app is ever exposed directly, or fronted by another
  CDN/proxy, a client could forge these headers and evade the bucket.
  The proper follow-up is S8 (``ProxyHeadersMiddleware`` with trusted
  hosts, making ``request.client.host`` trustworthy) — out of scope
  for this piece.
* Process-local, in-memory state — same caveat as the existing
  in-memory per-tenant limiter: not shared across workers/instances.
  On Railway (single instance) that is acceptable for a 20/min
  failure bucket; a Redis-backed version would reuse the
  ``RedisRateLimiter`` pattern if multi-instance ever matters.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from typing import Deque, Dict

from fastapi import HTTPException, Request

from app.config import get_settings
from app.rate_limit import RateLimitConfig

logger = logging.getLogger("memorybridge.security")


def client_ip(request: Request) -> str:
    """Best-effort client IP for the failed-auth bucket.

    Leftmost ``X-Forwarded-For`` entry first (on Railway this is the
    real client IP — see the module docstring), then ``X-Real-IP``,
    then the direct peer (the proxy). Never returns key material.
    """
    xff = request.headers.get("x-forwarded-for")
    if xff:
        first = xff.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("x-real-ip")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


class AuthFailureLimiter:
    """Sliding-window counter of FAILED authentications, keyed by IP.

    ``check`` peeks (raises 429 when full, records nothing);
    ``record`` appends one failure. Split on purpose — see the module
    docstring. Thread-safe; empty buckets are evicted so the map does
    not grow unboundedly.
    """

    def __init__(self, config: RateLimitConfig):
        self.config = config
        self._events: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _pruned(self, ip: str, now: float) -> Deque[float]:
        cutoff = now - self.config.window_seconds
        bucket = self._events[ip]
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        return bucket

    def check(self, ip: str) -> None:
        """Raise 429 (with Retry-After) if this IP's failure bucket is full.

        Peek-only: does not record anything, so a successful
        authentication never consumes the bucket.
        """
        now = time.monotonic()
        with self._lock:
            bucket = self._pruned(ip, now)
            if len(bucket) >= self.config.requests:
                retry_after = max(
                    1, int(self.config.window_seconds - (now - bucket[0]))
                )
                logger.warning(
                    "auth_rate_limited ip=%s failures=%d window_seconds=%d",
                    ip,
                    len(bucket),
                    self.config.window_seconds,
                )
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed authentication attempts",
                    headers={"Retry-After": str(retry_after)},
                )
            if not bucket:
                self._events.pop(ip, None)

    def record(self, ip: str) -> None:
        """Record one failed authentication attempt for this IP."""
        now = time.monotonic()
        with self._lock:
            bucket = self._pruned(ip, now)
            bucket.append(now)
            self._gc(now)

    def _gc(self, now: float) -> None:
        cutoff = now - self.config.window_seconds
        stale = []
        for key, dq in self._events.items():
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if not dq:
                stale.append(key)
        for key in stale:
            self._events.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


def build_auth_fail_limiter() -> AuthFailureLimiter:
    settings = get_settings()
    return AuthFailureLimiter(
        RateLimitConfig(
            requests=settings.auth_fail_rate_limit.requests,
            window_seconds=settings.auth_fail_rate_limit.window_seconds,
        )
    )


# Constructed at import once settings env is available (same pattern as
# app.rate_limit.rate_limiter).
auth_fail_limiter: AuthFailureLimiter = build_auth_fail_limiter()
