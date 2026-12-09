"""PR-B auth-hardening tests: trusted proxies, Redis auth-fail
limiter, signup IP bucketing, /metrics gating, key-recovery
throttling.

Semantics pinned here (see app/auth_rate_limit.py):

* Forwarding headers count only from a direct peer inside
  TRUSTED_PROXY_CIDRS (default private+loopback). From a trusted
  peer the X-Forwarded-For chain is walked right-to-left to the
  first untrusted hop; spoofed entries left of it are ignored, and
  a public direct peer cannot spoof at all.
* The Redis failed-auth limiter matches the in-memory limiter's
  allow/block sequence and falls back to an in-memory shadow on
  Redis errors (protection continues per-process, warning logged).
* Signup buckets on the real client IP, /metrics requires the admin
  key, and key-recovery prove/cancel/complete share the IP-level
  failed-auth bucket in addition to the per-request lock.

Redis tests use fakeredis (already in requirements.txt; CI has no
Redis service). Live-Redis parity beyond fakeredis semantics needs
prod verification — the limiter uses only ZREMRANGEBYSCORE / ZCARD /
ZRANGE / ZADD / EXPIRE / SCAN / DELETE via a transactional pipeline.
"""

import base64
import os
import time
import uuid
from datetime import timedelta

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
os.environ.setdefault("SERVICE_API_KEYS", "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz")
os.environ.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))

import fakeredis
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import routers.billing as billing_module
import routers.key_recovery as key_recovery_module
from app.auth_rate_limit import (
    AuthFailureLimiter,
    RedisAuthFailureLimiter,
    build_auth_fail_limiter,
    client_ip,
)
from app.config import clear_settings_cache, get_settings
from app.models import KeyRecoveryRequest, utc_now
from app.rate_limit import InMemoryRateLimiter, RateLimitConfig
from main import app
from tests.conftest import (
    ADMIN_HEADERS,
    SERVICE_HEADERS,
    TestingSessionLocal,
    api_client,  # noqa: F401  (fixture)
    client,
)

TRUSTED_PEER = "10.0.0.5"  # private: trusted under the default CIDRs
PUBLIC_PEER = "203.0.113.50"  # public: never trusted by default
WRONG_CODE = "ZZZZ-ZZZZ-ZZZZ-ZZZZ"  # non-hex: can never match a code


@pytest.fixture(autouse=True)
def _fresh_settings():
    clear_settings_cache()
    yield
    clear_settings_cache()


class _Req:
    """Minimal request double: lowercase header keys, fixed peer."""

    def __init__(self, headers, host):
        self.headers = headers
        self.client = type("C", (), {"host": host})() if host else None


def _client_with_peer(peer_host):
    """TestClient whose TCP peer is ``peer_host`` (proxy simulation)."""

    async def _with_peer(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = (peer_host, 54321)
        await app(scope, receive, send)

    return TestClient(_with_peer)


def _set_trusted(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TRUSTED_PROXY_CIDRS", raising=False)
    else:
        monkeypatch.setenv("TRUSTED_PROXY_CIDRS", value)
    clear_settings_cache()


# --- client_ip: spoofing from untrusted peers -------------------------------


def test_spoofed_xff_from_public_peer_is_ignored():
    """A public direct peer forging X-Forwarded-For keeps its own IP."""
    req = _Req({"x-forwarded-for": "198.51.100.9, 10.0.0.1"}, PUBLIC_PEER)
    assert client_ip(req) == PUBLIC_PEER


def test_spoofed_x_real_ip_from_public_peer_is_ignored():
    req = _Req({"x-real-ip": "198.51.100.9"}, PUBLIC_PEER)
    assert client_ip(req) == PUBLIC_PEER


def test_no_peer_is_unknown_and_headers_ignored():
    req = _Req({"x-forwarded-for": "198.51.100.9"}, None)
    assert client_ip(req) == "unknown"


# --- client_ip: trusted-peer chain walking ----------------------------------


def test_trusted_peer_xff_resolves_to_first_untrusted_hop():
    """Right-to-left walk: trusted hops skipped, spoofed left entries
    (client-supplied) never trusted."""
    req = _Req(
        {"x-forwarded-for": "203.0.113.66, 198.51.100.9, 10.0.0.1, 172.16.0.2"},
        TRUSTED_PEER,
    )
    assert client_ip(req) == "198.51.100.9"


def test_trusted_peer_all_trusted_xff_returns_leftmost():
    req = _Req({"x-forwarded-for": "192.168.1.20, 10.0.0.1"}, TRUSTED_PEER)
    assert client_ip(req) == "192.168.1.20"


def test_trusted_peer_invalid_xff_hop_falls_back_to_peer():
    """A broken hop stops the walk: nothing beyond it is trusted."""
    req = _Req({"x-forwarded-for": "198.51.100.9, garbage, 10.0.0.1"}, TRUSTED_PEER)
    assert client_ip(req) == TRUSTED_PEER
    req = _Req({"x-forwarded-for": "unknown"}, TRUSTED_PEER)
    assert client_ip(req) == TRUSTED_PEER


def test_x_real_ip_honoured_only_from_trusted_peer():
    assert client_ip(_Req({"x-real-ip": "198.51.100.10"}, TRUSTED_PEER)) == "198.51.100.10"
    # XFF wins over X-Real-IP when both are present from a trusted peer.
    req = _Req(
        {"x-forwarded-for": "198.51.100.9, 10.0.0.1", "x-real-ip": "198.51.100.99"},
        TRUSTED_PEER,
    )
    assert client_ip(req) == "198.51.100.9"
    # An invalid X-Real-IP from a trusted peer falls back to the peer.
    assert client_ip(_Req({"x-real-ip": "not-an-ip"}, TRUSTED_PEER)) == TRUSTED_PEER


def test_client_ip_ipv6_and_mapped_forms():
    # Loopback IPv6 peer is trusted by default; bracketed/port XFF
    # entries parse and canonicalise.
    req = _Req({"x-forwarded-for": "[2001:db8::1]:443, ::1"}, "::1")
    assert client_ip(req) == "2001:db8::1"
    # IPv4-mapped IPv6 client collapses to its IPv4 form (one bucket).
    req = _Req({"x-forwarded-for": "::ffff:198.51.100.9, 10.0.0.1"}, TRUSTED_PEER)
    assert client_ip(req) == "198.51.100.9"
    # IPv4:port entries parse.
    req = _Req({"x-forwarded-for": "198.51.100.9:51234, 10.0.0.1"}, TRUSTED_PEER)
    assert client_ip(req) == "198.51.100.9"


# --- TRUSTED_PROXY_CIDRS config ---------------------------------------------


def test_trusted_proxy_default_is_private_and_loopback(monkeypatch):
    _set_trusted(monkeypatch, None)
    networks = [str(n) for n in get_settings().trusted_proxy_cidrs]
    assert networks == [
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "::1/128",
    ]
    # Blank behaves like unset.
    _set_trusted(monkeypatch, "  ")
    assert len(get_settings().trusted_proxy_cidrs) == 5


def test_trusted_proxy_explicit_list_replaces_default(monkeypatch):
    """An explicit list is used exactly: a public proxy becomes
    trusted and private peers stop being trusted."""
    _set_trusted(monkeypatch, "203.0.113.0/24")
    req = _Req({"x-forwarded-for": "198.51.100.9"}, PUBLIC_PEER)
    assert client_ip(req) == "198.51.100.9"
    req = _Req({"x-forwarded-for": "198.51.100.9"}, TRUSTED_PEER)
    assert client_ip(req) == TRUSTED_PEER


def test_trusted_proxy_bare_ip_and_none_sentinel(monkeypatch):
    _set_trusted(monkeypatch, "10.0.0.5")
    assert [str(n) for n in get_settings().trusted_proxy_cidrs] == ["10.0.0.5/32"]
    assert client_ip(_Req({"x-forwarded-for": "198.51.100.9"}, TRUSTED_PEER)) == "198.51.100.9"
    assert client_ip(_Req({"x-forwarded-for": "198.51.100.9"}, "10.0.0.6")) == "10.0.0.6"

    _set_trusted(monkeypatch, "none")
    assert get_settings().trusted_proxy_cidrs == ()
    assert client_ip(_Req({"x-forwarded-for": "198.51.100.9"}, TRUSTED_PEER)) == TRUSTED_PEER


def test_trusted_proxy_malformed_fails_closed(monkeypatch):
    _set_trusted(monkeypatch, "10.0.0.0/8,not-a-cidr")
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_CIDRS"):
        get_settings()
    _set_trusted(monkeypatch, " , ,")
    with pytest.raises(RuntimeError, match="TRUSTED_PROXY_CIDRS"):
        get_settings()


# --- Redis failed-auth limiter ----------------------------------------------


@pytest.fixture()
def fake_redis():
    return fakeredis.FakeRedis(decode_responses=True)


def _make_limiters(fake, requests=20, window_seconds=60):
    config = RateLimitConfig(requests=requests, window_seconds=window_seconds)
    return {
        "memory": AuthFailureLimiter(config),
        "redis": RedisAuthFailureLimiter(config, fake),
    }


@pytest.mark.parametrize("backend", ["memory", "redis"])
def test_auth_fail_limiter_parity_20_then_blocked(fake_redis, backend):
    """Same allow/block sequence as production defaults: the first
    20 failures pass the peek, the next check is a 429."""
    limiter = _make_limiters(fake_redis)[backend]
    ip = "198.51.100.9"
    limiter.check(ip)  # empty bucket: passes, records nothing
    for _ in range(20):
        limiter.check(ip)
        limiter.record(ip)
    with pytest.raises(HTTPException) as exc_info:
        limiter.check(ip)
    assert exc_info.value.status_code == 429
    assert exc_info.value.detail == "Too many failed authentication attempts"
    assert 1 <= int(exc_info.value.headers["Retry-After"]) <= 60
    # Another IP is unaffected; reset clears the bucket.
    limiter.check("198.51.100.10")
    limiter.reset()
    limiter.check(ip)


def test_redis_auth_fail_window_expiry(fake_redis, monkeypatch):
    class FakeClock:
        def __init__(self):
            self.now = 1_700_000_000.0

        def __call__(self):
            return self.now

    clock = FakeClock()
    monkeypatch.setattr(time, "time", clock)
    limiter = RedisAuthFailureLimiter(RateLimitConfig(2, 60), fake_redis)
    limiter.record("198.51.100.9")
    limiter.record("198.51.100.9")
    with pytest.raises(HTTPException):
        limiter.check("198.51.100.9")
    clock.now += 61
    limiter.check("198.51.100.9")  # window expired: passes again


def test_redis_auth_fail_shared_across_instances(fake_redis):
    """Two limiter objects on one Redis share the bucket (the
    multi-instance point of the Redis backend)."""
    config = RateLimitConfig(2, 60)
    first = RedisAuthFailureLimiter(config, fake_redis)
    second = RedisAuthFailureLimiter(config, fake_redis)
    first.record("198.51.100.9")
    second.record("198.51.100.9")
    with pytest.raises(HTTPException):
        first.check("198.51.100.9")


def test_redis_auth_fail_reset_scoped_to_authfail_keys(fake_redis):
    limiter = RedisAuthFailureLimiter(RateLimitConfig(1, 60), fake_redis)
    limiter.record("198.51.100.9")
    fake_redis.set("mb:rl:keep", "keep-me")
    limiter.reset()
    assert fake_redis.keys("mb:authfail:*") == []
    assert fake_redis.get("mb:rl:keep") == "keep-me"
    limiter.check("198.51.100.9")


class _RaisingRedis:
    """Redis double whose every command fails like a dead server."""

    def pipeline(self, **kwargs):
        import redis as redis_lib

        raise redis_lib.exceptions.ConnectionError("redis down")

    def scan_iter(self, **kwargs):
        import redis as redis_lib

        raise redis_lib.exceptions.ConnectionError("redis down")


def test_redis_auth_fail_fallback_engages_on_redis_errors(caplog):
    """Redis down: protection continues via the in-memory shadow and
    the fallback is logged (never fail-open, never fail-closed)."""
    limiter = RedisAuthFailureLimiter(RateLimitConfig(3, 60), _RaisingRedis())
    with caplog.at_level("WARNING", logger="memorybridge.security"):
        for _ in range(3):
            limiter.record("198.51.100.9")
        with pytest.raises(HTTPException) as exc_info:
            limiter.check("198.51.100.9")
    assert exc_info.value.status_code == 429
    assert "auth_fail_redis_unavailable_falling_back_to_memory" in caplog.text


def test_redis_auth_fail_fallback_is_warm_when_outage_starts(fake_redis):
    """Records mirror into the shadow, so an outage mid-burst does
    not reset the attacker's allowance."""
    limiter = RedisAuthFailureLimiter(RateLimitConfig(3, 60), fake_redis)
    limiter.record("198.51.100.9")
    limiter.record("198.51.100.9")
    limiter._redis = _RaisingRedis()  # Redis dies mid-burst
    limiter.record("198.51.100.9")
    with pytest.raises(HTTPException):
        limiter.check("198.51.100.9")


def test_build_auth_fail_limiter_no_redis_url_returns_memory(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    clear_settings_cache()
    assert isinstance(build_auth_fail_limiter(), AuthFailureLimiter)


def test_build_auth_fail_limiter_bad_redis_url_falls_back(monkeypatch, caplog):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6399/0")
    clear_settings_cache()
    with caplog.at_level("ERROR", logger="memorybridge.security"):
        limiter = build_auth_fail_limiter()
    assert isinstance(limiter, AuthFailureLimiter)
    assert "redis_auth_fail_limiter_unavailable_falling_back_to_memory" in caplog.text
    # Our log line must not carry the (credential-bearing) URL; the
    # redis traceback may name host:port, which is not a secret.
    assert "redis://127.0.0.1:6399/0" not in caplog.text


def test_build_auth_fail_limiter_with_working_redis(monkeypatch, fake_redis):
    monkeypatch.setattr("redis.Redis.from_url", lambda url, **kwargs: fake_redis)
    monkeypatch.setenv("REDIS_URL", "redis://fake-redis:6379/0")
    clear_settings_cache()
    limiter = build_auth_fail_limiter()
    assert isinstance(limiter, RedisAuthFailureLimiter)
    limiter.record("198.51.100.9")
    assert fake_redis.zcard("mb:authfail:198.51.100.9") == 1


# --- Signup bucket keyed by real client IP -----------------------------------


def _signup_payload(slug):
    return {
        "company_name": f"Hardening {slug}",
        "slug": slug,
        "email": f"{slug}@example.com",
        "plan_code": "free",
    }


def _slug():
    return f"hb-{uuid.uuid4().hex[:12]}"


def test_signup_bucket_keyed_by_real_client_ip(api_client, monkeypatch):
    """Two clients behind a trusted proxy get separate signup
    buckets; the same client shares one."""
    monkeypatch.setattr(
        billing_module, "rate_limiter", InMemoryRateLimiter(RateLimitConfig(2, 60))
    )
    proxied = _client_with_peer(TRUSTED_PEER)
    client_a = {"X-Forwarded-For": "198.51.100.1"}
    client_b = {"X-Forwarded-For": "198.51.100.2"}

    assert proxied.post("/v1/billing/signup", json=_signup_payload(_slug()), headers=client_a).status_code == 201
    assert proxied.post("/v1/billing/signup", json=_signup_payload(_slug()), headers=client_a).status_code == 201
    assert proxied.post("/v1/billing/signup", json=_signup_payload(_slug()), headers=client_a).status_code == 429
    # A different real client behind the same proxy is unaffected.
    assert proxied.post("/v1/billing/signup", json=_signup_payload(_slug()), headers=client_b).status_code == 201


def test_signup_bucket_ignores_spoofed_xff_from_public_peer(api_client, monkeypatch):
    """Rotating forged XFF from a public peer does not mint fresh
    signup buckets: the bucket is the peer itself."""
    monkeypatch.setattr(
        billing_module, "rate_limiter", InMemoryRateLimiter(RateLimitConfig(2, 60))
    )
    direct = _client_with_peer(PUBLIC_PEER)
    for spoof in ("198.51.100.1", "198.51.100.2"):
        resp = direct.post(
            "/v1/billing/signup",
            json=_signup_payload(_slug()),
            headers={"X-Forwarded-For": spoof},
        )
        assert resp.status_code == 201
    resp = direct.post(
        "/v1/billing/signup",
        json=_signup_payload(_slug()),
        headers={"X-Forwarded-For": "198.51.100.3"},
    )
    assert resp.status_code == 429


# --- /metrics gating ----------------------------------------------------------


def test_metrics_requires_admin_key(api_client):
    assert client.get("/metrics").status_code == 401
    wrong = {"X-MemoryBridge-Admin-Key": "mba_wrong_admin_key_aaaaaaaaaaaaaaaaaaaa"}
    assert client.get("/metrics", headers=wrong).status_code == 401
    # A service key is not an admin key.
    assert client.get("/metrics", headers=SERVICE_HEADERS).status_code == 401
    resp = client.get("/metrics", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert "memorybridge_requests_total" in resp.text


def test_health_and_ready_stay_public(api_client):
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200


def test_metrics_disabled_still_404_with_and_without_key(api_client, monkeypatch):
    monkeypatch.setenv("METRICS_ENABLED", "false")
    clear_settings_cache()
    assert client.get("/metrics").status_code == 404
    assert client.get("/metrics", headers=ADMIN_HEADERS).status_code == 404


def test_metrics_fails_closed_when_admin_not_configured(api_client, monkeypatch):
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    clear_settings_cache()
    resp = client.get("/metrics", headers=ADMIN_HEADERS)
    assert resp.status_code == 503


# --- Key-recovery IP throttling ----------------------------------------------


def _signup(http, headers=None):
    slug = _slug()
    resp = http.post(
        "/v1/billing/signup", json=_signup_payload(slug), headers=headers or {}
    )
    assert resp.status_code == 201, resp.text
    return slug, resp.json()


def _start(http, slug, key_id, headers=None):
    resp = http.post(
        "/v1/key-recovery/start",
        json={"slug": slug, "key_id": key_id},
        headers=headers or {},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["recovery_request_id"]


def _prove(http, request_id, code, headers=None):
    return http.post(
        f"/v1/key-recovery/{request_id}/prove",
        json={"code": code},
        headers=headers or {},
    )


def _set_available_at_past(request_id):
    db = TestingSessionLocal()
    try:
        req = db.query(KeyRecoveryRequest).filter(KeyRecoveryRequest.id == request_id).one()
        req.available_at = utc_now() - timedelta(hours=1)
        db.commit()
    finally:
        db.close()


def _small_auth_bucket(monkeypatch, requests):
    limiter = AuthFailureLimiter(RateLimitConfig(requests=requests, window_seconds=60))
    monkeypatch.setattr(key_recovery_module, "auth_fail_limiter", limiter)
    return limiter


def test_prove_wrong_codes_hit_ip_bucket_across_requests(api_client, monkeypatch):
    """Wrong codes accumulate per IP across requests (in addition to
    the per-request 5/15-min lock): once the bucket fills, even the
    CORRECT code is 429'd from that IP, while another IP succeeds."""
    _small_auth_bucket(monkeypatch, 7)
    proxied = _client_with_peer(TRUSTED_PEER)

    slug_a, body_a = _signup(proxied)
    req_a = _start(proxied, slug_a, body_a["key_id"])
    for _ in range(4):
        resp = _prove(proxied, req_a, WRONG_CODE)
        assert resp.status_code == 401, resp.text
        assert resp.json()["detail"]["error"] == "invalid_recovery_code"

    slug_b, body_b = _signup(proxied)
    req_b = _start(proxied, slug_b, body_b["key_id"])
    for _ in range(3):
        assert _prove(proxied, req_b, WRONG_CODE).status_code == 401

    # Bucket full (7): the correct code from the same IP is 429'd by
    # the auth-fail bucket, not by the per-request lock (only 3 wrong
    # attempts on this request).
    resp = _prove(proxied, req_b, body_b["recovery_codes"][0])
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"] == "Too many failed authentication attempts"
    assert resp.headers.get("Retry-After") is not None
    status = proxied.get(f"/v1/key-recovery/{req_b}")
    assert status.json()["failed_attempts"] == 3
    assert status.json()["locked_until"] is None

    # The same correct code from another client IP succeeds.
    resp = _prove(
        proxied,
        req_b,
        body_b["recovery_codes"][0],
        headers={"X-Forwarded-For": "198.51.100.77"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "pending_delay"


def test_recovery_correct_flow_works_under_limits(api_client, monkeypatch):
    """Under the bucket limit the full flow is unchanged: wrong
    codes 401, correct prove 200, complete after the delay 200."""
    _small_auth_bucket(monkeypatch, 5)
    proxied = _client_with_peer(TRUSTED_PEER)
    slug, body = _signup(proxied)
    request_id = _start(proxied, slug, body["key_id"])

    assert _prove(proxied, request_id, WRONG_CODE).status_code == 401
    assert _prove(proxied, request_id, WRONG_CODE).status_code == 401
    proved = _prove(proxied, request_id, body["recovery_codes"][0])
    assert proved.status_code == 200, proved.text

    _set_available_at_past(request_id)
    done = proxied.post(f"/v1/key-recovery/{request_id}/complete")
    assert done.status_code == 200, done.text
    status = proxied.get(
        "/v1/billing/status",
        headers={"X-MemoryBridge-Key": done.json()["api_key"]},
    )
    assert status.status_code == 200


def test_cancel_wrong_codes_hit_ip_bucket(api_client, monkeypatch):
    _small_auth_bucket(monkeypatch, 3)
    proxied = _client_with_peer(TRUSTED_PEER)
    slug, body = _signup(proxied)
    request_id = _start(proxied, slug, body["key_id"])

    for _ in range(3):
        resp = proxied.post(
            f"/v1/key-recovery/{request_id}/cancel", json={"code": WRONG_CODE}
        )
        assert resp.status_code == 401, resp.text

    # Correct cancel code, same IP: bucket 429.
    resp = proxied.post(
        f"/v1/key-recovery/{request_id}/cancel",
        json={"code": body["recovery_codes"][1]},
    )
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"] == "Too many failed authentication attempts"

    # From another IP the same code cancels (and is burned).
    resp = proxied.post(
        f"/v1/key-recovery/{request_id}/cancel",
        json={"code": body["recovery_codes"][1]},
        headers={"X-Forwarded-For": "198.51.100.78"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"


def test_complete_blocked_when_ip_bucket_full(api_client, monkeypatch):
    """Complete checks the bucket before processing: an IP in the
    penalty box cannot complete, another IP can."""
    _small_auth_bucket(monkeypatch, 3)
    proxied = _client_with_peer(TRUSTED_PEER)
    other_ip = {"X-Forwarded-For": "198.51.100.88"}

    # Fill the default-IP bucket with prove failures on tenant A.
    slug_a, body_a = _signup(proxied)
    req_a = _start(proxied, slug_a, body_a["key_id"])
    for _ in range(3):
        assert _prove(proxied, req_a, WRONG_CODE).status_code == 401

    # Tenant B recovers from the other IP and becomes completable.
    slug_b, body_b = _signup(proxied, headers=other_ip)
    req_b = _start(proxied, slug_b, body_b["key_id"], headers=other_ip)
    assert _prove(proxied, req_b, body_b["recovery_codes"][0], headers=other_ip).status_code == 200
    _set_available_at_past(req_b)

    resp = proxied.post(f"/v1/key-recovery/{req_b}/complete")
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"] == "Too many failed authentication attempts"

    resp = proxied.post(f"/v1/key-recovery/{req_b}/complete", headers=other_ip)
    assert resp.status_code == 200, resp.text
    assert resp.json()["api_key"].startswith("mbs_")


def test_prove_general_rate_limiter_applies(api_client, monkeypatch):
    """The general per-IP rate limiter also guards prove: past its
    limit the 429 is the rate limiter's, even with auth bucket room."""
    monkeypatch.setattr(
        key_recovery_module,
        "rate_limiter",
        InMemoryRateLimiter(RateLimitConfig(2, 60)),
    )
    proxied = _client_with_peer(TRUSTED_PEER)
    slug, body = _signup(proxied)
    request_id = _start(proxied, slug, body["key_id"])

    assert _prove(proxied, request_id, WRONG_CODE).status_code == 401
    assert _prove(proxied, request_id, WRONG_CODE).status_code == 401
    resp = _prove(proxied, request_id, body["recovery_codes"][0])
    assert resp.status_code == 429, resp.text
    assert resp.json()["detail"] == "Rate limit exceeded"
