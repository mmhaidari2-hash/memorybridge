"""Redis rate limiter tests (G4) — fakeredis-backed, no real Redis needed.

Covers app/rate_limit.py RedisRateLimiter.check (84-110), reset (117-118)
and the Redis branch of build_rate_limiter (134-142), which were entirely
uncovered (see ten-out-of-ten/piece-tests/REPORT.md §3 G4).

The clock is faked with monkeypatch (same pattern as the in-memory tests
in this file, which fake time.monotonic). fakeredis reads time.time() on
every command to advance its own expiry clock, so the fake clock moves
the limiter's window math and fakeredis's key expiry together.

NOTE on member uniqueness: RedisRateLimiter.check builds its sorted-set
member as f"{now}:{threading.get_ident()}:{id(self)}" (rate_limit.py:88),
so two checks at the *same* frozen clock value produce the *same* member
and ZADD collapses them into one entry. Tests below therefore advance
the fake clock between successive checks for one identity. In production
this cannot bite in practice (each check is a Redis round-trip, far
longer than time.time()'s ~0.5us resolution), but the member would be
more robust with a counter/uuid suffix.
"""

import base64
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
os.environ.setdefault("SERVICE_API_KEYS", "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz")
os.environ.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))

import time

import fakeredis
import pytest
from fastapi import HTTPException

from app.config import clear_settings_cache
from app.rate_limit import (
    InMemoryRateLimiter,
    RateLimitConfig,
    RedisRateLimiter,
    build_rate_limiter,
)


class FakeClock:
    """Controllable time.time() replacement; call to read, advance to move."""

    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock(monkeypatch):
    clk = FakeClock()
    monkeypatch.setattr(time, "time", clk)
    return clk


@pytest.fixture()
def fake_redis():
    return fakeredis.FakeRedis(decode_responses=True)


def make_limiter(fake, requests=2, window_seconds=60):
    return RedisRateLimiter(RateLimitConfig(requests, window_seconds), fake)


# --- RedisRateLimiter.check: over-limit -> 429 + Retry-After ---


def test_redis_limiter_allows_up_to_limit_then_429(fake_redis):
    limiter = make_limiter(fake_redis, requests=2, window_seconds=60)

    limiter.check("key-a")
    limiter.check("key-a")

    with pytest.raises(HTTPException) as exc_info:
        limiter.check("key-a")

    assert exc_info.value.status_code == 429
    assert exc_info.value.detail == "Rate limit exceeded"
    assert "Retry-After" in exc_info.value.headers
    retry_after = int(exc_info.value.headers["Retry-After"])
    assert 1 <= retry_after <= 60


def test_redis_limiter_retry_after_uses_oldest_member(fake_redis, clock):
    """Retry-After = window - age of the oldest member in the window.

    Deterministic: first request at t, over-limit request at t+10 in a
    60s window -> Retry-After must be exactly 50 (rate_limit.py:102-103).
    """
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)

    limiter.check("key-a")
    clock.advance(10)

    with pytest.raises(HTTPException) as exc_info:
        limiter.check("key-a")

    assert exc_info.value.status_code == 429
    assert exc_info.value.headers["Retry-After"] == "50"


def test_redis_retry_after_defaults_to_window_when_oldest_vanishes(fake_redis, clock):
    """Defensive branch (rate_limit.py:109): if the key empties between the
    undo and the ZRANGE (concurrent reset / key expiry race), Retry-After
    falls back to the full window instead of failing on an empty ZRANGE."""

    class VanishingZrange:
        """fakeredis passthrough whose ZRANGE reports the key as gone."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def zrange(self, *args, **kwargs):
            self._inner.delete("mb:rl:key-a")
            return []

    limiter = RedisRateLimiter(
        RateLimitConfig(1, 60), VanishingZrange(fake_redis)
    )
    limiter.check("key-a")
    clock.advance(1)

    with pytest.raises(HTTPException) as exc_info:
        limiter.check("key-a")

    assert exc_info.value.status_code == 429
    assert exc_info.value.headers["Retry-After"] == "60"


def test_redis_limiter_isolated_by_identity(fake_redis):
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)

    limiter.check("key-a")
    limiter.check("key-b")

    with pytest.raises(HTTPException):
        limiter.check("key-a")
    with pytest.raises(HTTPException):
        limiter.check("key-b")


def test_redis_limiter_shared_across_instances(fake_redis):
    """Two limiter objects on one Redis share the bucket (multi-worker point)."""
    first = make_limiter(fake_redis, requests=1, window_seconds=60)
    second = make_limiter(fake_redis, requests=1, window_seconds=60)

    first.check("shared-key")

    with pytest.raises(HTTPException) as exc_info:
        second.check("shared-key")

    assert exc_info.value.status_code == 429


# --- Optimistic-add undo: no phantom member ---


def test_redis_over_limit_undo_leaves_no_phantom_member(fake_redis, clock):
    """The over-limit ZADD is undone (rate_limit.py:98-99).

    After the 429 the sorted set must hold exactly the one real member:
    a phantom would survive window expiry and steal a slot from the
    next window's first request.
    """
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)

    limiter.check("key-a")
    clock.advance(1)

    with pytest.raises(HTTPException):
        limiter.check("key-a")

    assert fake_redis.zcard("mb:rl:key-a") == 1

    # Still over limit inside the window (the real member is still there).
    clock.advance(1)
    with pytest.raises(HTTPException):
        limiter.check("key-a")
    assert fake_redis.zcard("mb:rl:key-a") == 1

    # Past the window the single real member expires and the next
    # request is admitted with exactly one member again.
    clock.advance(60)
    limiter.check("key-a")
    assert fake_redis.zcard("mb:rl:key-a") == 1


# --- Window expiry ---


def test_redis_limiter_window_expiry(fake_redis, clock):
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)

    limiter.check("key-a")
    clock.advance(30)

    with pytest.raises(HTTPException):
        limiter.check("key-a")

    clock.advance(31)  # t+61: past the 60s window
    limiter.check("key-a")  # admitted again, no exception


def test_redis_limiter_key_gets_ttl(fake_redis):
    """check() sets EXPIRE window+1 so idle keys vanish (rate_limit.py:95)."""
    limiter = make_limiter(fake_redis, requests=2, window_seconds=60)
    limiter.check("key-a")

    ttl = fake_redis.ttl("mb:rl:key-a")
    assert 1 <= ttl <= 61


# --- reset() scope ---


def test_redis_limiter_reset_scoped_to_rate_limit_keys(fake_redis):
    """reset() deletes only mb:rl:* keys, nothing else in the shared Redis."""
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)
    limiter.check("key-a")
    limiter.check("key-b")
    fake_redis.set("other:key", "keep-me")
    fake_redis.set("mb:rlx:decoy", "keep-me-too")  # looks similar, no match

    limiter.reset()

    assert fake_redis.keys("mb:rl:*") == []
    assert fake_redis.get("other:key") == "keep-me"
    assert fake_redis.get("mb:rlx:decoy") == "keep-me-too"
    limiter.check("key-a")  # admitted again after reset


def test_redis_limiter_reset_after_limit_allows_again(fake_redis):
    limiter = make_limiter(fake_redis, requests=1, window_seconds=60)
    limiter.check("key-a")

    with pytest.raises(HTTPException):
        limiter.check("key-a")

    limiter.reset()
    limiter.check("key-a")  # no exception


# --- build_rate_limiter ---


def test_build_rate_limiter_no_redis_url_returns_memory(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    clear_settings_cache()
    try:
        limiter = build_rate_limiter()
    finally:
        clear_settings_cache()

    assert isinstance(limiter, InMemoryRateLimiter)


@pytest.mark.parametrize(
    "bad_url",
    [
        "redis://127.0.0.1:6399/0",  # nothing listening: connection refused
        "not-a-redis-url",  # malformed: redis-py rejects the URL
    ],
)
def test_build_rate_limiter_bad_redis_url_falls_back_to_memory(
    monkeypatch, caplog, bad_url
):
    """Redis unavailable -> memory limiter + the fallback is logged.

    This is the Redis-unavailable-falls-back-to-memory path
    (rate_limit.py:143-148): production keeps serving (in-memory) instead
    of crashing at boot when Redis is down.
    """
    monkeypatch.setenv("REDIS_URL", bad_url)
    clear_settings_cache()
    try:
        with caplog.at_level("ERROR", logger="memorybridge.rate_limit"):
            limiter = build_rate_limiter()
    finally:
        clear_settings_cache()

    assert isinstance(limiter, InMemoryRateLimiter)
    assert "redis_rate_limiter_unavailable_falling_back_to_memory" in caplog.text
    # The URL must never reach the log: Redis URLs can embed credentials.
    assert bad_url not in caplog.text
    limiter.check("still-works")  # the fallback limiter actually limits


def test_build_rate_limiter_with_working_redis_returns_redis_limiter(
    monkeypatch, fake_redis
):
    """A reachable Redis -> RedisRateLimiter backed by that client."""
    monkeypatch.setattr(
        "redis.Redis.from_url", lambda url, **kwargs: fake_redis
    )
    monkeypatch.setenv("REDIS_URL", "redis://fake-redis:6379/0")
    clear_settings_cache()
    try:
        limiter = build_rate_limiter()
    finally:
        clear_settings_cache()

    assert isinstance(limiter, RedisRateLimiter)
    assert limiter._redis is fake_redis
    limiter.check("probe-key")
    assert fake_redis.zcard("mb:rl:probe-key") == 1
