"""S3 regression tests: failed-auth rate limiting (F3, hard-test round 2).

Round 2 proved 120 bad keys → 120×401, 0×429 live. These tests prove
the fix with the app's TestClient: failures past the bucket threshold
are rejected 429 with Retry-After BEFORE any key hashing/lookup, while
a legitimate key from another IP still gets 200s and successes never
consume the bucket.

The production default is 20 failures/min/IP. Tests use a small
limit (5) via a swapped limiter instance so no test sleeps 60s.
No existing test is touched.
"""

import base64
import os
import time

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
os.environ.setdefault(
    "SERVICE_API_KEYS", "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
)
os.environ.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import app.service_auth as service_auth
from app.auth_rate_limit import AuthFailureLimiter, client_ip
from app.config import clear_settings_cache, get_settings
from app.rate_limit import RateLimitConfig
from main import app
from tests.conftest import ADMIN_HEADERS, SERVICE_HEADERS

BAD_KEY = "mbs_wrong_key_aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_IP = "203.0.113.7"
# PR-B: forwarding headers are honoured only from a trusted direct
# peer. TestClient reports no peer, so XFF tests run through a
# wrapper that presents a private (default-trusted) proxy peer —
# the same shape as Railway's edge in production.
TRUSTED_PEER = "10.0.0.5"


def _client_with_peer(peer_host):
    async def _with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = (peer_host, 54321)
        await app(scope, receive, send)

    return TestClient(_with_peer)


@pytest.fixture()
def small_auth_bucket(monkeypatch):
    """Swap in a 5-failures/60s bucket for the service-auth module."""
    limiter = AuthFailureLimiter(RateLimitConfig(requests=5, window_seconds=60))
    monkeypatch.setattr(service_auth, "auth_fail_limiter", limiter)
    return limiter


def _bad_key_headers():
    return {"X-MemoryBridge-Key": BAD_KEY}


def test_120_bad_keys_then_429s(api_client, small_auth_bucket):
    """Mirror of the round-2 F3 burst: 120 bad keys, 429s after threshold."""
    statuses = []
    retry_afters = []
    # 60 garbage keys + 60 well-formed-but-wrong keys, as in round 2.
    keys = [f"garbage-key-{i}" for i in range(60)]
    keys += ["mbs_" + "x" * 43 for _ in range(60)]
    for key in keys:
        resp = api_client.get(
            "/v1/billing/status", headers={"X-MemoryBridge-Key": key}
        )
        statuses.append(resp.status_code)
        if resp.status_code == 429:
            retry_afters.append(resp.headers.get("Retry-After"))

    assert statuses[:5] == [401] * 5, "first 5 failures are plain 401s"
    assert statuses[5:] == [429] * 115, "every attempt past the bucket is 429"
    assert len(retry_afters) == 115
    assert all(
        ra is not None and int(ra) >= 1 for ra in retry_afters
    ), "every 429 carries a positive Retry-After"


def test_legitimate_key_unaffected_from_other_ip(api_client, small_auth_bucket):
    """A legitimate key from a different IP still gets 200 right after a burst.

    PR-B: the "other IP" arrives via X-Forwarded-For from a trusted
    proxy peer (see _client_with_peer); from an untrusted peer the
    header would be ignored (covered in test_auth_hardening.py).
    """
    proxied = _client_with_peer(TRUSTED_PEER)
    for _ in range(10):
        resp = proxied.get("/v1/billing/status", headers=_bad_key_headers())
        assert resp.status_code in (401, 429)
    # Blocked IP is now 429-only for auth...
    assert (
        proxied.get("/v1/billing/status", headers=_bad_key_headers()).status_code
        == 429
    )
    # ...but the same legitimate key from another IP is unaffected.
    resp = proxied.get(
        "/v1/billing/status",
        headers={**SERVICE_HEADERS, "X-Forwarded-For": OTHER_IP},
    )
    assert resp.status_code == 200


def test_same_ip_legitimate_key_blocked_while_bucket_full(
    api_client, small_auth_bucket
):
    """KNOWN TRADE-OFF (per-IP bucket): a valid key from an IP whose
    failure bucket is full is also 429'd until the window passes. This
    is the NAT/shared-IP collateral of keying the bucket on IP alone —
    pinned here so the behaviour is a deliberate, visible choice, not
    an accident. See PIECE.md."""
    for _ in range(5):
        assert (
            api_client.get("/v1/billing/status", headers=_bad_key_headers()).status_code
            == 401
        )
    resp = api_client.get("/v1/billing/status", headers=SERVICE_HEADERS)
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After") is not None


def test_successful_auth_does_not_consume_bucket(api_client, small_auth_bucket):
    """10 successful authentications between failures change nothing:
    the 5th failure is still a 401 and only the 6th attempt is 429."""
    for _ in range(4):
        assert (
            api_client.get("/v1/billing/status", headers=_bad_key_headers()).status_code
            == 401
        )
    for _ in range(10):
        assert (
            api_client.get("/v1/billing/status", headers=SERVICE_HEADERS).status_code
            == 200
        )
    assert (
        api_client.get("/v1/billing/status", headers=_bad_key_headers()).status_code
        == 401
    )
    assert (
        api_client.get("/v1/billing/status", headers=_bad_key_headers()).status_code
        == 429
    )


def test_valid_key_volume_does_not_trip_auth_bucket(api_client, small_auth_bucket):
    """30 valid requests: no 429 from the auth bucket, and the
    per-tenant limiter is untouched (still 200s — conftest sets its
    limit to 1000)."""
    for _ in range(30):
        assert (
            api_client.get("/v1/billing/status", headers=SERVICE_HEADERS).status_code
            == 200
        )
    # Bucket is still empty: a bad key now gets a plain 401, not a 429.
    assert (
        api_client.get("/v1/billing/status", headers=_bad_key_headers()).status_code
        == 401
    )


def test_missing_key_counts_toward_bucket(api_client, small_auth_bucket):
    """Requests with no key at all are failed auth too: 5×401 then 429."""
    for _ in range(5):
        assert api_client.get("/v1/billing/status").status_code == 401
    assert api_client.get("/v1/billing/status").status_code == 429


def test_bucket_keyed_on_first_untrusted_forwarded_hop(api_client, small_auth_bucket):
    """PR-B semantics (replaces leftmost-XFF trust): from a trusted
    proxy peer, the bucket key is the first UNTRUSTED hop walking
    X-Forwarded-For right-to-left. Trusted hops are skipped; entries
    left of the first untrusted hop are client-supplied and ignored,
    so a spoofed leftmost entry cannot move the bucket. (The old
    leftmost rule bucketed "198.51.100.9, 203.0.113.99" on
    198.51.100.9; the rightmost untrusted hop 203.0.113.99 is the
    client the trusted chain actually saw, so it now gets its own
    bucket — strictly stronger against spoofing.)"""
    proxied = _client_with_peer(TRUSTED_PEER)
    headers_a = {**_bad_key_headers(), "X-Forwarded-For": "198.51.100.9, 10.0.0.1"}
    for _ in range(5):
        assert proxied.get("/v1/billing/status", headers=headers_a).status_code == 401
    assert proxied.get("/v1/billing/status", headers=headers_a).status_code == 429

    headers_b = {**_bad_key_headers(), "X-Forwarded-For": "198.51.100.10, 10.0.0.1"}
    assert proxied.get("/v1/billing/status", headers=headers_b).status_code == 401

    # Rightmost untrusted hop is a different client: fresh bucket.
    headers_a2 = {**_bad_key_headers(), "X-Forwarded-For": "198.51.100.9, 203.0.113.99"}
    assert proxied.get("/v1/billing/status", headers=headers_a2).status_code == 401

    # A spoofed entry left of the real client does not move the bucket.
    headers_spoof = {
        **_bad_key_headers(),
        "X-Forwarded-For": "203.0.113.66, 198.51.100.9, 10.0.0.1",
    }
    assert proxied.get("/v1/billing/status", headers=headers_spoof).status_code == 429


def test_admin_failed_auth_rate_limited(api_client, small_auth_bucket):
    """The admin dependency gets the same pre-lookup bucket; a valid
    admin key from another IP is unaffected. PR-B: the other IP
    arrives via a trusted proxy peer (see _client_with_peer)."""
    proxied = _client_with_peer(TRUSTED_PEER)
    wrong = {"X-MemoryBridge-Admin-Key": "mba_wrong_admin_key_aaaaaaaaaaaaaaaaaaaa"}
    payload = {"name": "S3 Test", "slug": "s3-admin-test"}
    for _ in range(5):
        assert (
            proxied.post("/v1/admin/tenants", json=payload, headers=wrong).status_code
            == 401
        )
    assert (
        proxied.post("/v1/admin/tenants", json=payload, headers=wrong).status_code
        == 429
    )
    resp = proxied.post(
        "/v1/admin/tenants",
        json={"name": "S3 Admin OK", "slug": "s3-admin-ok"},
        headers={**ADMIN_HEADERS, "X-Forwarded-For": OTHER_IP},
    )
    assert resp.status_code == 201


def test_bucket_empties_after_window(monkeypatch):
    """Unit-level: after the window passes the bucket is empty again
    (no sleeping — the monotonic clock is faked)."""
    limiter = AuthFailureLimiter(RateLimitConfig(requests=2, window_seconds=10))
    limiter.record("1.2.3.4")
    limiter.record("1.2.3.4")
    with pytest.raises(HTTPException) as exc_info:
        limiter.check("1.2.3.4")
    assert exc_info.value.status_code == 429

    base = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: base + 11.0)
    limiter.check("1.2.3.4")  # no raise: window expired


def test_client_ip_trusted_peer_forwarded_chain():
    """client_ip() unit checks (PR-B): from a trusted peer the first
    untrusted XFF hop wins; X-Real-IP is the fallback; direct peer
    is the last resort. The full spoof/trust matrix lives in
    test_auth_hardening.py."""

    class _Req:
        def __init__(self, headers, host):
            self.headers = headers
            self.client = type("C", (), {"host": host})() if host else None

    assert (
        client_ip(_Req({"x-forwarded-for": "198.51.100.9, 10.0.0.1"}, "10.0.0.5"))
        == "198.51.100.9"
    )
    assert client_ip(_Req({"x-real-ip": "198.51.100.10"}, "10.0.0.5")) == "198.51.100.10"
    assert client_ip(_Req({}, "10.0.0.5")) == "10.0.0.5"
    assert client_ip(_Req({}, None)) == "unknown"
    # Spoofed headers from an untrusted public peer are ignored.
    assert (
        client_ip(_Req({"x-forwarded-for": "198.51.100.9"}, "203.0.113.1"))
        == "203.0.113.1"
    )


def test_default_config_is_20_per_minute(monkeypatch):
    """Production defaults are 20 failures / 60s when the env vars are unset."""
    monkeypatch.delenv("MEMORYBRIDGE_AUTH_FAIL_LIMIT", raising=False)
    monkeypatch.delenv("MEMORYBRIDGE_AUTH_FAIL_WINDOW_SECONDS", raising=False)
    clear_settings_cache()
    try:
        settings = get_settings()
        assert settings.auth_fail_rate_limit.requests == 20
        assert settings.auth_fail_rate_limit.window_seconds == 60
    finally:
        clear_settings_cache()


def test_limit_and_window_are_env_configurable(monkeypatch):
    """Env overrides are honoured (this is how tests/ops tune the bucket)."""
    monkeypatch.setenv("MEMORYBRIDGE_AUTH_FAIL_LIMIT", "7")
    monkeypatch.setenv("MEMORYBRIDGE_AUTH_FAIL_WINDOW_SECONDS", "30")
    clear_settings_cache()
    try:
        settings = get_settings()
        assert settings.auth_fail_rate_limit.requests == 7
        assert settings.auth_fail_rate_limit.window_seconds == 30
    finally:
        clear_settings_cache()
