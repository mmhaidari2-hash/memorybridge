"""G19 (Phase B Wave 1): mocked-``requests`` tests for the client lib.

``memorybridge_client.py`` is the lowest-covered module (62% — phase-A
audit REPORT.md §3 G19): ``tests/test_quickstart_client.py`` covers
the happy paths against the live test app, but every
``raise_for_status`` error path and every ``MemoryBridgeAdminClient``
method's failure mode is uncovered, so a wrong URL, wrong method or
wrong payload in the client ships silently.

These tests mock ``requests`` (no network, no server) and assert each
method hits the right URL / method / headers / body and surfaces HTTP
errors, plus the constructor rejects empty keys. The live round-trip
stays in ``test_quickstart_client.py``; this file pins the wire
contract. The verb is pinned too: only the expected ``requests``
verb is a recorder — the other two raise, so a method calling the
wrong verb fails loudly instead of recording a plausible-looking call.
"""

import pytest
import requests

import memorybridge_client
from memorybridge_client import MemoryBridgeAdminClient, MemoryBridgeClient

BASE_URL = "http://api.example.test"
SERVICE_KEY = "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz"
ADMIN_KEY = "mba_test_admin_key_abcdefghijklmnopqrstuvwxyz012345"


class _FakeResponse:
    """Minimal ``requests.Response`` stand-in: ``json()`` +
    ``raise_for_status()`` are all the client ever touches."""

    def __init__(self, payload=None, status_code=200, error=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status_code
        self._error = error

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self._error is not None:
            raise self._error


class _Recorder:
    """Records every mocked ``requests`` call and returns a configured
    ``_FakeResponse``. ``error`` makes ``raise_for_status`` raise, so
    the client's error-surfacing path is exercised too."""

    def __init__(self, payload=None, error=None):
        self.calls = []
        self.payload = payload if payload is not None else {"ok": True}
        self.error = error

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return _FakeResponse(self.payload, error=self.error)


def _wrong_verb(*args, **kwargs):
    raise AssertionError("client called the wrong requests verb")


def _recorder_for(monkeypatch, verb, payload=None, error=None):
    """Patch all three verbs: ``verb`` records, the other two raise."""
    recorder = _Recorder(payload=payload, error=error)
    for other in ("post", "put", "get"):
        monkeypatch.setattr(
            memorybridge_client.requests,
            other,
            recorder if other == verb else _wrong_verb,
        )
    return recorder


def _assert_call(record, path, json_body, headers, timeout=10):
    """Exactly one call, to the right URL, with the right headers/body
    — through the verb the test armed (the other verbs would raise)."""
    assert len(record.calls) == 1
    url, kwargs = record.calls[0]
    assert url == f"{BASE_URL}{path}"
    assert kwargs["headers"] == headers
    assert kwargs["timeout"] == timeout
    if json_body is None:
        assert "json" not in kwargs
    else:
        assert kwargs["json"] == json_body


SERVICE_HEADERS = {"X-MemoryBridge-Key": SERVICE_KEY}
ADMIN_HEADERS = {"X-MemoryBridge-Admin-Key": ADMIN_KEY}


# --- Constructor ------------------------------------------------------------


@pytest.mark.parametrize("key", ["", None])
def test_service_client_rejects_empty_key(key):
    with pytest.raises(ValueError, match="service_api_key is required"):
        MemoryBridgeClient(BASE_URL, key)


@pytest.mark.parametrize("key", ["", None])
def test_admin_client_rejects_empty_key(key):
    with pytest.raises(ValueError, match="admin_api_key is required"):
        MemoryBridgeAdminClient(BASE_URL, key)


def test_base_url_trailing_slash_stripped():
    assert MemoryBridgeClient(BASE_URL + "///", SERVICE_KEY).base_url == BASE_URL
    assert MemoryBridgeAdminClient(BASE_URL + "/", ADMIN_KEY).base_url == BASE_URL


def test_custom_timeout_is_passed_through(monkeypatch):
    record = _recorder_for(monkeypatch, "get")
    client = MemoryBridgeClient(BASE_URL, SERVICE_KEY, timeout=7)
    assert client.billing_status() == {"ok": True}
    _assert_call(record, "/v1/billing/status", None, SERVICE_HEADERS, timeout=7)


# --- MemoryBridgeClient: wire contract --------------------------------------


def test_create_user(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"user_token": "mb_abc"})
    client = MemoryBridgeClient(BASE_URL, SERVICE_KEY)
    assert client.create_user("Mahdi") == {"user_token": "mb_abc"}
    _assert_call(record, "/v1/auth/token", {"full_name": "Mahdi"}, SERVICE_HEADERS)


def test_create_user_without_name(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"user_token": "mb_abc"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).create_user()
    _assert_call(record, "/v1/auth/token", {"full_name": None}, SERVICE_HEADERS)


def test_store(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"summary": "s"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).store(
        "mb_user", "hello", session_token="sess-1", stage="onboarding"
    )
    _assert_call(
        record,
        "/v1/memory/store",
        {
            "user_token": "mb_user",
            "session_token": "sess-1",
            "stage": "onboarding",
            "summary": "hello",
        },
        SERVICE_HEADERS,
    )


def test_recall(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"summary": "s"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).recall("mb_user", "sess-1")
    _assert_call(
        record,
        "/v1/memory/recall",
        {"user_token": "mb_user", "session_token": "sess-1"},
        SERVICE_HEADERS,
    )


def test_update(monkeypatch):
    record = _recorder_for(monkeypatch, "put", {"summary": "new"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).update(
        "mb_user", "sess-1", summary="new", stage="later"
    )
    _assert_call(
        record,
        "/v1/memory/update",
        {
            "user_token": "mb_user",
            "session_token": "sess-1",
            "stage": "later",
            "summary": "new",
        },
        SERVICE_HEADERS,
    )


def test_delete(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"deleted": True})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).delete("mb_user", "sess-1")
    _assert_call(
        record,
        "/v1/memory/delete",
        {"user_token": "mb_user", "session_token": "sess-1"},
        SERVICE_HEADERS,
    )


def test_list_sessions(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"sessions": []})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).list_sessions("mb_user")
    _assert_call(
        record,
        "/v1/memory/list",
        {"user_token": "mb_user"},
        SERVICE_HEADERS,
    )


def test_billing_status(monkeypatch):
    record = _recorder_for(monkeypatch, "get", {"plan": "free"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).billing_status()
    _assert_call(record, "/v1/billing/status", None, SERVICE_HEADERS)


def test_create_checkout(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"checkout_url": "https://pay.example/1"})
    MemoryBridgeClient(BASE_URL, SERVICE_KEY).create_checkout("starter", "a@b.c")
    _assert_call(
        record,
        "/v1/billing/checkout",
        {"plan_code": "starter", "customer_email": "a@b.c"},
        SERVICE_HEADERS,
    )


# --- MemoryBridgeAdminClient: wire contract ---------------------------------


def test_admin_create_tenant(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"slug": "acme"})
    MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY).create_tenant("Acme AI", "acme")
    _assert_call(
        record,
        "/v1/admin/tenants",
        {"name": "Acme AI", "slug": "acme"},
        ADMIN_HEADERS,
    )


def test_admin_create_api_key(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"api_key": "mbs_new"})
    MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY).create_api_key("tenant-1", "production")
    _assert_call(
        record,
        "/v1/admin/tenants/tenant-1/keys",
        {"name": "production"},
        ADMIN_HEADERS,
    )


def test_admin_revoke_api_key(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"revoked": True})
    MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY).revoke_api_key("key-1")
    _assert_call(record, "/v1/admin/keys/key-1/revoke", None, ADMIN_HEADERS)


def test_admin_suspend_tenant(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"status": "suspended"})
    MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY).suspend_tenant("tenant-1")
    _assert_call(record, "/v1/admin/tenants/tenant-1/suspend", None, ADMIN_HEADERS)


def test_admin_assign_plan(monkeypatch):
    record = _recorder_for(monkeypatch, "post", {"plan": "starter"})
    MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY).assign_plan("tenant-1", "starter")
    _assert_call(
        record,
        "/v1/admin/tenants/tenant-1/plan",
        {"plan_code": "starter"},
        ADMIN_HEADERS,
    )


# --- Error surfacing: every raise_for_status path ---------------------------
#
# One case per client method: a 4xx/5xx must propagate as
# ``requests.HTTPError`` (the client must not swallow it or return a
# half-parsed body), with the request still having gone out on the
# right verb to the right URL.


_SERVICE_METHODS = [
    ("create_user", ("Mahdi",), {}, "post", "/v1/auth/token"),
    ("store", ("mb_user", "hello"), {}, "post", "/v1/memory/store"),
    ("recall", ("mb_user", "sess-1"), {}, "post", "/v1/memory/recall"),
    ("update", ("mb_user", "sess-1"), {}, "put", "/v1/memory/update"),
    ("delete", ("mb_user", "sess-1"), {}, "post", "/v1/memory/delete"),
    ("list_sessions", ("mb_user",), {}, "post", "/v1/memory/list"),
    ("billing_status", (), {}, "get", "/v1/billing/status"),
    ("create_checkout", ("starter",), {}, "post", "/v1/billing/checkout"),
]

_ADMIN_METHODS = [
    ("create_tenant", ("Acme", "acme"), {}, "post", "/v1/admin/tenants"),
    ("create_api_key", ("tenant-1", "prod"), {}, "post", "/v1/admin/tenants/tenant-1/keys"),
    ("revoke_api_key", ("key-1",), {}, "post", "/v1/admin/keys/key-1/revoke"),
    ("suspend_tenant", ("tenant-1",), {}, "post", "/v1/admin/tenants/tenant-1/suspend"),
    ("assign_plan", ("tenant-1", "starter"), {}, "post", "/v1/admin/tenants/tenant-1/plan"),
]

_HTTP_ERROR = requests.HTTPError("403 Client Error: Forbidden")


@pytest.mark.parametrize("name,args,kwargs,verb,path", _SERVICE_METHODS)
def test_service_method_surfaces_http_error(monkeypatch, name, args, kwargs, verb, path):
    record = _recorder_for(monkeypatch, verb, error=_HTTP_ERROR)
    client = MemoryBridgeClient(BASE_URL, SERVICE_KEY)
    with pytest.raises(requests.HTTPError, match="403 Client Error"):
        getattr(client, name)(*args, **kwargs)
    assert len(record.calls) == 1
    assert record.calls[0][0] == f"{BASE_URL}{path}"


@pytest.mark.parametrize("name,args,kwargs,verb,path", _ADMIN_METHODS)
def test_admin_method_surfaces_http_error(monkeypatch, name, args, kwargs, verb, path):
    record = _recorder_for(monkeypatch, verb, error=_HTTP_ERROR)
    client = MemoryBridgeAdminClient(BASE_URL, ADMIN_KEY)
    with pytest.raises(requests.HTTPError, match="403 Client Error"):
        getattr(client, name)(*args, **kwargs)
    assert len(record.calls) == 1
    assert record.calls[0][0] == f"{BASE_URL}{path}"
