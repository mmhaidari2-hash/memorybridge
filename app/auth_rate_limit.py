"""Failed-authentication rate limiting (S3, hard-test round 2 F3).

Problem (piece3-security-r2.md §1): ``verify_service_api_key`` only
reached ``rate_limiter.check()`` AFTER a key verified, so invalid keys
401'd first and never consumed any bucket. 120 bad keys → 120×401,
0×429, each attempt costing two hashes + a DB ``IN`` lookup: unlimited
leaked-key testing at full speed and a free DB-query DoS path.

Fix: a small failed-auth bucket (~20 failures/min per client IP),
checked BEFORE any key hashing or DB lookup, with logging. Only
failures consume the bucket; successful authentications never do.

Design:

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
* Client IP (auth hardening, PR-B): forwarding headers are honoured
  ONLY when the direct peer (``request.client.host``) is inside
  ``TRUSTED_PROXY_CIDRS`` (default: private + loopback ranges, which
  covers Railway's private edge proxy). From a trusted peer the
  ``X-Forwarded-For`` chain is walked RIGHT-TO-LEFT, skipping trusted
  hops; the first untrusted address is the client, and anything to
  its left is client-supplied and ignored (it may be spoofed). A
  public direct peer is never trusted, so forged
  ``X-Forwarded-For`` / ``X-Real-IP`` from a directly-exposed app
  cannot move the bucket. This replaces the earlier Railway-only
  "leftmost XFF" trust (and its S8 follow-up): the trust is now
  scoped to ``client_ip()`` instead of rewriting
  ``request.client.host`` globally via proxy middleware, so logging
  and every other consumer keep seeing the real TCP peer.
* Backends: ``RedisAuthFailureLimiter`` (shared sorted-set bucket,
  selected when ``REDIS_URL`` is configured, mirroring
  ``app.rate_limit.RedisRateLimiter``) and the process-local
  ``AuthFailureLimiter`` otherwise. On Redis errors the Redis
  limiter falls back to an in-memory shadow limiter — brute-force
  protection continues per-process instead of failing open (no
  protection) or closed (everyone locked out on a Redis blip) — and
  logs a throttled warning. Every Redis ``record`` is mirrored into
  the shadow, so the fallback bucket already holds this process's
  failure history when an outage starts; counts recorded during an
  outage are not merged back into Redis afterwards (the 60s window
  bounds that divergence).
"""

from __future__ import annotations

import ipaddress
import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Protocol, Tuple, Union

from fastapi import HTTPException, Request

from app.config import IPNetwork, get_settings
from app.rate_limit import RateLimitConfig

logger = logging.getLogger("memorybridge.security")

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]


def _canonical_ip(ip: IPAddress) -> str:
    """Canonical bucket-key form of an IP.

    IPv4-mapped IPv6 addresses (``::ffff:203.0.113.7``, seen behind
    dual-stack proxies) collapse to their IPv4 form so the same
    client cannot split its bucket across representations.
    """
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def _parse_ip(value: str) -> Optional[IPAddress]:
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _parse_forwarded_entry(entry: str) -> Optional[IPAddress]:
    """Parse one X-Forwarded-For / X-Real-IP entry, or None if invalid.

    Accepts plain IPs plus the bracketed/port forms some proxies emit
    (``[2001:db8::1]:443``, ``203.0.113.7:443``). Anything else
    (``unknown``, garbage, non-canonical IPv4 spellings that
    ``ipaddress`` rejects) is invalid — callers must not bucket on
    attacker-chosen strings.
    """
    candidate = entry.strip()
    if not candidate:
        return None
    if candidate.startswith("["):
        end = candidate.find("]")
        if end <= 0:
            return None
        candidate = candidate[1:end]
    elif candidate.count(":") == 1:
        host, _, port = candidate.rpartition(":")
        if port.isdigit():
            candidate = host
    return _parse_ip(candidate)


def _is_trusted_proxy(ip: IPAddress, networks: Tuple[IPNetwork, ...]) -> bool:
    candidates: Tuple[IPAddress, ...] = (ip,)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates = (ip, ip.ipv4_mapped)
    for candidate in candidates:
        for network in networks:
            if candidate.version == network.version and candidate in network:
                return True
    return False


def client_ip(request: Request) -> str:
    """Client IP for rate-limit bucketing, with trusted-proxy checks.

    * No direct peer (in-process test transports): ``"unknown"``.
    * Direct peer outside ``TRUSTED_PROXY_CIDRS``: the peer itself.
      Forwarding headers are ignored — a public peer forging
      ``X-Forwarded-For`` cannot evade or move its bucket.
    * Direct peer inside ``TRUSTED_PROXY_CIDRS``: walk
      ``X-Forwarded-For`` right-to-left skipping trusted hops and
      return the first untrusted address (entries left of it are
      client-supplied and never trusted). If every hop is trusted,
      the leftmost entry is the client. An invalid entry stops the
      walk and the trusted peer is returned instead of trusting
      anything beyond the broken hop. With no usable XFF, a valid
      ``X-Real-IP`` from the trusted peer is honoured, then the peer.

    Never returns key material; returned IPs are canonicalised.
    """
    peer_host = None
    if request.client is not None and request.client.host:
        peer_host = request.client.host
    if not peer_host:
        return "unknown"

    peer_ip = _parse_ip(peer_host)
    if peer_ip is None:
        # A non-IP peer string can only come from the transport
        # itself (never from a header), so bucketing on it is safe;
        # forwarding headers stay untrusted.
        return peer_host.strip()

    networks = get_settings().trusted_proxy_cidrs
    if not _is_trusted_proxy(peer_ip, networks):
        return _canonical_ip(peer_ip)

    xff = request.headers.get("x-forwarded-for")
    if xff:
        entries = [entry.strip() for entry in xff.split(",") if entry.strip()]
        if entries:
            leftmost: Optional[IPAddress] = None
            for entry in reversed(entries):
                hop = _parse_forwarded_entry(entry)
                if hop is None:
                    # Broken hop: nothing left of it can be trusted.
                    return _canonical_ip(peer_ip)
                leftmost = hop
                if not _is_trusted_proxy(hop, networks):
                    return _canonical_ip(hop)
            # Every hop trusted: the leftmost entry is the client
            # (leftmost is set because entries is non-empty).
            if leftmost is not None:
                return _canonical_ip(leftmost)
            return _canonical_ip(peer_ip)

    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        parsed = _parse_forwarded_entry(real_ip)
        if parsed is not None:
            return _canonical_ip(parsed)
    return _canonical_ip(peer_ip)


class AuthFailureLimiterProtocol(Protocol):
    """Shared interface of the in-memory and Redis failure buckets."""

    config: RateLimitConfig

    def check(self, ip: str) -> None: ...

    def record(self, ip: str) -> None: ...

    def reset(self) -> None: ...


class AuthFailureLimiter:
    """Sliding-window counter of FAILED authentications, keyed by IP.

    ``check`` peeks (raises 429 when full, records nothing);
    ``record`` appends one failure. Split on purpose — see the module
    docstring. Thread-safe; empty buckets are evicted so the map does
    not grow unboundedly. Process-local: on multi-instance deploys
    use ``RedisAuthFailureLimiter`` (selected via ``REDIS_URL``).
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


class RedisAuthFailureLimiter:
    """Shared sliding-window failure bucket via Redis sorted sets.

    Same two-phase semantics as ``AuthFailureLimiter``: ``check`` is
    an atomic prune+count peek (transactional pipeline), ``record``
    is an atomic prune+add. Scores are wall-clock ``time.time()``
    (monotonic clocks are not comparable across processes). Members
    carry a UUID suffix so same-timestamp failures never collapse
    into one sorted-set entry.

    Failure mode (deliberate): on any Redis error the limiter falls
    back to an in-memory shadow limiter and logs a throttled warning
    — protection continues per-process. Failing open would silently
    drop brute-force protection; failing closed would lock every
    client out on a Redis blip. Records are mirrored into the shadow
    on the success path too, so the fallback bucket is already warm
    when an outage starts.
    """

    # At most one fallback warning per minute per process: an outage
    # must stay visible without flooding the log per auth attempt.
    _FALLBACK_LOG_INTERVAL_SECONDS = 60.0

    def __init__(self, config: RateLimitConfig, redis_client):
        self.config = config
        self._redis = redis_client
        self._fallback = AuthFailureLimiter(config)
        self._fallback_log_lock = threading.Lock()
        self._last_fallback_log = 0.0

    @staticmethod
    def _key(ip: str) -> str:
        return f"mb:authfail:{ip}"

    def _log_fallback(self, ip: str, exc: Exception) -> None:
        now = time.monotonic()
        with self._fallback_log_lock:
            if now - self._last_fallback_log < self._FALLBACK_LOG_INTERVAL_SECONDS:
                return
            self._last_fallback_log = now
        logger.warning(
            "auth_fail_redis_unavailable_falling_back_to_memory ip=%s error=%s",
            ip,
            type(exc).__name__,
        )

    def check(self, ip: str) -> None:
        key = self._key(ip)
        now = time.time()
        window = self.config.window_seconds
        cutoff = now - window
        try:
            pipe = self._redis.pipeline(transaction=True)
            pipe.zremrangebyscore(key, 0, cutoff)
            pipe.zcard(key)
            pipe.zrange(key, 0, 0, withscores=True)
            _, count, oldest = pipe.execute()
            if count >= self.config.requests:
                if oldest:
                    retry_after = max(1, int(window - (now - oldest[0][1])))
                else:
                    retry_after = window
                logger.warning(
                    "auth_rate_limited ip=%s failures=%d window_seconds=%d",
                    ip,
                    count,
                    window,
                )
                raise HTTPException(
                    status_code=429,
                    detail="Too many failed authentication attempts",
                    headers={"Retry-After": str(retry_after)},
                )
        except HTTPException:
            raise
        except Exception as exc:
            self._log_fallback(ip, exc)
            self._fallback.check(ip)

    def record(self, ip: str) -> None:
        key = self._key(ip)
        now = time.time()
        window = self.config.window_seconds
        cutoff = now - window
        member = f"{now}:{uuid.uuid4().hex}"
        try:
            pipe = self._redis.pipeline(transaction=True)
            pipe.zremrangebyscore(key, 0, cutoff)
            pipe.zadd(key, {member: now})
            pipe.expire(key, window + 1)
            pipe.execute()
        except Exception as exc:
            self._log_fallback(ip, exc)
        # Mirror into the shadow exactly once: on success it keeps the
        # fallback bucket warm; on Redis failure it IS the record.
        self._fallback.record(ip)

    def reset(self) -> None:
        try:
            for key in self._redis.scan_iter(match="mb:authfail:*"):
                self._redis.delete(key)
        except Exception as exc:
            self._log_fallback("-", exc)
        self._fallback.reset()


def build_auth_fail_limiter() -> AuthFailureLimiterProtocol:
    """Build the failed-auth limiter, Redis-backed when configured.

    Mirrors ``app.rate_limit.build_rate_limiter``: ``REDIS_URL`` set
    and reachable -> Redis; otherwise in-memory (with the fallback
    logged). Short socket timeouts keep a hung Redis from hanging
    the auth path — the runtime fallback engages instead.
    """
    settings = get_settings()
    config = RateLimitConfig(
        requests=settings.auth_fail_rate_limit.requests,
        window_seconds=settings.auth_fail_rate_limit.window_seconds,
    )
    redis_url = settings.redis_url
    if redis_url:
        try:
            import redis

            client = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_timeout=2,
                socket_connect_timeout=2,
            )
            client.ping()
            logger.info("auth_fail_limiter_backend=redis")
            return RedisAuthFailureLimiter(config, client)
        except Exception:
            # No URL in the log line: Redis URLs can embed credentials.
            logger.exception(
                "redis_auth_fail_limiter_unavailable_falling_back_to_memory"
            )

    logger.warning(
        "auth_fail_limiter_backend=memory "
        "(set REDIS_URL for multi-worker / multi-instance production safety)"
    )
    return AuthFailureLimiter(config)


# Constructed at import once settings env is available (same pattern as
# app.rate_limit.rate_limiter).
auth_fail_limiter: AuthFailureLimiterProtocol = build_auth_fail_limiter()
