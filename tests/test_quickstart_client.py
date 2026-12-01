"""Regression tests: the Quickstart Python client must work as printed.

Customer-satisfaction audit (1 Dec 2026) found the documented first API
call fails verbatim: ``memorybridge_client.py`` defined TWO ``__init__``s
in one class, so the admin one (``admin_api_key``) shadowed the service
one and ``MemoryBridgeClient(base_url, service_api_key=...)`` — exactly
as the Quickstart prints it — raised ``TypeError``. Positional use was
worse: the key was sent as ``X-MemoryBridge-Admin-Key`` and every call
401d. The fix splits the client into ``MemoryBridgeClient`` (service
keys) and ``MemoryBridgeAdminClient`` (admin keys).

These tests construct the client EXACTLY as the Quickstart does
(keyword ``service_api_key``) and run a create-user + store + recall
round-trip against the test DB, routing the client's ``requests`` calls
into the in-process TestClient so no network is needed.
"""

from urllib.parse import urlparse

import pytest

import memorybridge_client
from memorybridge_client import MemoryBridgeAdminClient, MemoryBridgeClient
from tests.conftest import (
    ADMIN_API_KEY,
    SERVICE_API_KEY,
    api_client,  # noqa: F401  (fixture)
    client,
)

BASE_URL = "http://testserver"
SUMMARY = "Prefers Farsi docs."


def _route_via_testclient(method):
    """Adapt a requests.(get|post|put) call into a TestClient request."""

    def _call(url, **kwargs):
        path = urlparse(url).path
        return client.request(
            method,
            path,
            json=kwargs.get("json"),
            headers=kwargs.get("headers"),
        )

    return _call


@pytest.fixture()
def routed_client(monkeypatch):
    """Make memorybridge_client's requests calls hit the test app."""
    monkeypatch.setattr(memorybridge_client.requests, "post", _route_via_testclient("POST"))
    monkeypatch.setattr(memorybridge_client.requests, "put", _route_via_testclient("PUT"))
    monkeypatch.setattr(memorybridge_client.requests, "get", _route_via_testclient("GET"))
    return client


def test_quickstart_construction_and_round_trip(api_client, routed_client):  # noqa: F811
    """Quickstart verbatim: keyword service_api_key, store + recall exact."""
    # Exactly as the Quickstart prints it (key value is the test key).
    mb = MemoryBridgeClient(BASE_URL, service_api_key=SERVICE_API_KEY)
    assert mb._headers == {"X-MemoryBridge-Key": SERVICE_API_KEY}

    user = mb.create_user("Mahdi")
    token = user["user_token"]
    assert token.startswith("mb_")

    stored = mb.store(token, summary=SUMMARY, stage="onboarding")
    assert stored["summary"] == SUMMARY
    assert stored["stage"] == "onboarding"

    memory = mb.recall(token, stored["session_token"])
    assert memory["summary"] == SUMMARY
    assert memory["session_token"] == stored["session_token"]
    assert memory["stage"] == "onboarding"


def test_quickstart_positional_key_is_service_key(api_client, routed_client):  # noqa: F811
    """Positional construction must also send the service header, not admin."""
    mb = MemoryBridgeClient(BASE_URL, SERVICE_API_KEY)
    assert mb._headers == {"X-MemoryBridge-Key": SERVICE_API_KEY}
    user = mb.create_user("Mahdi")
    assert user["user_token"].startswith("mb_")


def test_admin_client_is_separate_class(api_client, routed_client):  # noqa: F811
    """Admin calls go through MemoryBridgeAdminClient with the admin header."""
    admin = MemoryBridgeAdminClient(BASE_URL, admin_api_key=ADMIN_API_KEY)
    assert admin._headers == {"X-MemoryBridge-Admin-Key": ADMIN_API_KEY}

    tenant = admin.create_tenant("Acme AI", "acme-ai")
    assert tenant["slug"] == "acme-ai"
    key = admin.create_api_key(tenant["id"], "production")
    assert key["api_key"]

    # The service client no longer accepts the admin keyword at all —
    # the shadowing constructor is gone.
    with pytest.raises(TypeError):
        MemoryBridgeClient(BASE_URL, admin_api_key=ADMIN_API_KEY)
