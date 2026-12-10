"""Paid-checkout gate (external-auditor verdict, 10 Dec 2026).

The auditor ruled that keeping card checkout open while the webhook
recovery sweeper is unwired and the refund/dispute events are not
subscribed is wrong. New Stripe Checkout sessions are therefore
gated behind PAID_CHECKOUT_ENABLED (default closed): merging this
change closes paid checkout; reopening is an explicit env change
after the sweeper boot proof and the webhook events land. Free
signup and existing subscribers' in-place plan changes are
unaffected.
"""

from app.config import clear_settings_cache
from tests.conftest import api_client, client  # noqa: F401


def _signup(plan_code, slug):
    return client.post(
        "/v1/billing/signup",
        json={
            "company_name": "Gate Co",
            "slug": slug,
            "email": "gate@example.com",
            "plan_code": plan_code,
        },
    )


def test_paid_signup_closed_when_gate_off(api_client, monkeypatch):
    monkeypatch.delenv("PAID_CHECKOUT_ENABLED", raising=False)
    clear_settings_cache()
    try:
        resp = _signup("starter", "gate-closed-co")
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"]["error"] == "paid_checkout_closed"
    finally:
        monkeypatch.setenv("PAID_CHECKOUT_ENABLED", "true")
        clear_settings_cache()


def test_free_signup_stays_open_when_gate_off(api_client, monkeypatch):
    monkeypatch.delenv("PAID_CHECKOUT_ENABLED", raising=False)
    clear_settings_cache()
    try:
        resp = _signup("free", "gate-free-co")
        assert resp.status_code == 201, resp.text
    finally:
        monkeypatch.setenv("PAID_CHECKOUT_ENABLED", "true")
        clear_settings_cache()


def test_checkout_endpoint_closed_when_gate_off(api_client, monkeypatch):
    signup = _signup("free", "gate-endpoint-co")
    assert signup.status_code == 201, signup.text
    api_key = signup.json()["api_key"]

    monkeypatch.delenv("PAID_CHECKOUT_ENABLED", raising=False)
    clear_settings_cache()
    try:
        resp = client.post(
            "/v1/billing/checkout",
            json={"plan_code": "starter"},
            headers={"X-MemoryBridge-Key": api_key},
        )
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"]["error"] == "paid_checkout_closed"
    finally:
        monkeypatch.setenv("PAID_CHECKOUT_ENABLED", "true")
        clear_settings_cache()


def test_billing_config_reports_the_gate(api_client, monkeypatch):
    monkeypatch.delenv("PAID_CHECKOUT_ENABLED", raising=False)
    clear_settings_cache()
    try:
        resp = client.get("/v1/billing/config")
        assert resp.status_code == 200, resp.text
        assert resp.json()["paid_checkout_enabled"] is False
    finally:
        monkeypatch.setenv("PAID_CHECKOUT_ENABLED", "true")
        clear_settings_cache()
    resp = client.get("/v1/billing/config")
    assert resp.json()["paid_checkout_enabled"] is True
