"""Polish PR — LOWS piece tests (F-R2-8, audit counter, 422 redaction).

(a) billing/status is exempt from the tenant rate limiter.
(b) the audit-write-failure counter renders at 0 from boot.
(d) 422 bodies no longer echo the full user_token (handler module;
    registered on the real app by the coordinator — see
    app/validation_errors.py for the main.py patch). Since M1,
    session_token is redacted the same way.

(c) pagination 422s were inspected and deliberately NOT changed: the
Pydantic messages are already explicit and field-located
("Input should be greater than or equal to 1", loc ["body", "limit"]),
so a custom validator would only reword them. No test for (c) here.
"""

import base64
import os

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(b"x" * 32).decode("ascii"))
os.environ.setdefault("SERVICE_API_KEYS", "mbs_test_service_key_abcdefghijklmnopqrstuvwxyz")
os.environ.setdefault("TOKEN_HASH_PEPPER", base64.b64encode(b"p" * 32).decode("ascii"))

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from app.config import get_settings, hash_service_api_key
from app.metrics import MetricsRegistry, metrics
from app.rate_limit import rate_limiter
from app.validation_errors import (
    redact_validation_errors,
    register_validation_error_handler,
)
from tests.conftest import ADMIN_HEADERS, SERVICE_API_KEY, SERVICE_HEADERS, api_client, client  # noqa: F401

USER_TOKEN = "polish-lows-user-token-abcdef123456"


# --- (a) F-R2-8: billing/status exempt from the tenant rate limiter -----


def test_billing_status_exempt_from_tenant_rate_limit(api_client):
    """After exhausting the 120/60s (test: 1000/60s) tenant budget,
    billing/status still returns 200 while a memory call returns 429."""
    budget = get_settings().rate_limit.requests
    identity = hash_service_api_key(SERVICE_API_KEY)
    for _ in range(budget):
        rate_limiter.check(identity)
    # The next tenant-limited call must 429 — prove the budget is spent.
    with pytest.raises(Exception):
        rate_limiter.check(identity)

    # billing/status: still 200, repeatedly (it must not consume budget).
    for _ in range(3):
        resp = client.get("/v1/billing/status", headers=SERVICE_HEADERS)
        assert resp.status_code == 200, resp.text

    # A memory call under the same key is still rate-limited.
    resp = client.post(
        "/v1/memory/list",
        json={"user_token": USER_TOKEN, "limit": 50, "offset": 0},
        headers=SERVICE_HEADERS,
    )
    assert resp.status_code == 429, resp.text
    assert "Retry-After" in resp.headers


def test_billing_status_still_requires_auth(api_client):
    """The exemption is from rate limiting, not from authentication."""
    resp = client.get("/v1/billing/status")
    assert resp.status_code == 401
    resp = client.get(
        "/v1/billing/status", headers={"X-MemoryBridge-Key": "mbs_wrong_key_1234567890"}
    )
    assert resp.status_code == 401


# --- (b) audit failure counter visible at 0 from boot --------------------


def test_audit_failure_counter_present_at_zero_on_fresh_registry():
    rendered = MetricsRegistry().render_prometheus()
    assert "memorybridge_audit_write_failures_total 0.0" in rendered
    assert "# TYPE memorybridge_audit_write_failures_total counter" in rendered


def test_audit_failure_counter_present_at_zero_in_metrics_endpoint(api_client):
    metrics.reset()
    # PR-B: /metrics requires the admin key; exposition unchanged.
    resp = client.get("/metrics", headers=ADMIN_HEADERS)
    assert resp.status_code == 200
    assert "memorybridge_audit_write_failures_total 0.0" in resp.text


def test_audit_failure_counter_survives_reset_at_zero():
    metrics.incr("memorybridge_audit_write_failures_total", 2)
    assert "memorybridge_audit_write_failures_total 2.0" in metrics.render_prometheus()
    metrics.reset()
    assert "memorybridge_audit_write_failures_total 0.0" in metrics.render_prometheus()


# --- (d) 422 bodies must not echo user_token -----------------------------


class _StorePayload(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    session_token: str = Field(min_length=16, max_length=256)
    summary: str


class _ListPayload(BaseModel):
    user_token: str = Field(min_length=16, max_length=256)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


@pytest.fixture()
def redacting_client():
    app = FastAPI()
    register_validation_error_handler(app)

    @app.post("/store")
    def _store(payload: _StorePayload):
        return {"ok": True}

    @app.post("/list")
    def _list(payload: _ListPayload):
        return {"ok": True}

    return TestClient(app, raise_server_exceptions=False)


def test_422_field_error_does_not_echo_user_token(redacting_client):
    resp = redacting_client.post(
        "/store",
        json={"user_token": "short", "session_token": "s1", "summary": "x"},
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    # "short" also appears inside the type name "string_too_short", so
    # check structurally: no error input may carry the submitted token.
    assert all(e.get("input") != "short" for e in detail)
    assert '"input":"short"' not in resp.text
    token_error = next(e for e in detail if e["loc"][-1] == "user_token")
    assert token_error["input"] == "[redacted]"
    assert token_error["msg"] == "String should have at least 16 characters"


def test_422_sibling_error_does_not_echo_user_token(redacting_client):
    """A missing-field error carries the whole body as its input dict —
    the token inside it must be redacted too."""
    resp = redacting_client.post(
        "/store",
        json={"user_token": USER_TOKEN, "session_token": "a-valid-session-token-1"},
    )
    assert resp.status_code == 422
    assert USER_TOKEN not in resp.text
    assert "a-valid-session-token-1" not in resp.text
    detail = resp.json()["detail"]
    missing = next(e for e in detail if e["type"] == "missing")
    assert missing["loc"][-1] == "summary"
    assert missing["input"]["user_token"] == "[redacted]"
    assert missing["input"]["session_token"] == "[redacted]"


def test_422_non_sensitive_errors_unchanged(redacting_client):
    resp = redacting_client.post(
        "/list", json={"user_token": USER_TOKEN, "limit": 0, "offset": 0}
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail[0]["loc"] == ["body", "limit"]
    assert detail[0]["input"] == 0
    assert "greater than or equal to 1" in detail[0]["msg"]


def test_redact_validation_errors_unit_level():
    errors = [
        {
            "type": "string_too_short",
            "loc": ("body", "user_token"),
            "msg": "String should have at least 16 characters",
            "input": USER_TOKEN,
            "ctx": {"min_length": 16},
        },
        {
            "type": "missing",
            "loc": ("body", "summary"),
            "msg": "Field required",
            "input": {"user_token": USER_TOKEN, "session_token": "x"},
        },
    ]
    redacted = redact_validation_errors(errors)
    assert redacted[0]["input"] == "[redacted]"
    assert redacted[1]["input"]["user_token"] == "[redacted]"
    # M1: session_token is sensitive too — it must be redacted as well.
    assert redacted[1]["input"]["session_token"] == "[redacted]"
    # The input list is not mutated.
    assert errors[0]["input"] == USER_TOKEN
    assert errors[1]["input"]["user_token"] == USER_TOKEN
    assert errors[1]["input"]["session_token"] == "x"


def test_register_validation_error_handler_returns_app():
    app = FastAPI()
    assert register_validation_error_handler(app) is app
