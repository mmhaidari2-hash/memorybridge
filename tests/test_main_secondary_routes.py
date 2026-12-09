"""G11 (Phase B Wave 1): lifespan and secondary main.py routes.

Phase-A audit REPORT.md §3 G11: ``main.py`` is 88% covered with dist
and the missing lines are all real behaviour — ``/ready`` DB-down →
503 (``:141-143``), ``/metrics`` with ``metrics_enabled=False`` → 404
(``:152``), the ``/billing/success`` + ``/billing/cancel`` SPA pages
(``:180, 184`` — never requested by any test even though the checkout
flow redirects there), favicon missing → 404 (``:249-252``), and the
background-schema-repair failure path (``:54-55``). Only one test in
the whole suite entered the app as a context manager
(``tests/test_audit_shutdown_batch.py:311``), so lifespan startup was
otherwise never executed under test.
"""

import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main as main_module
import scripts.ensure_schema as ensure_schema_module
from app.config import clear_settings_cache
from app.database import get_db
from main import app
from tests.conftest import ADMIN_HEADERS, api_client, client, override_get_db  # noqa: F401

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"


@pytest.fixture(autouse=True)
def _fresh_settings():
    clear_settings_cache()
    yield
    clear_settings_cache()


def _require_web_dist():
    if not WEB_DIST.exists():
        pytest.skip("web/dist not built in this environment")


def _spa_home_bytes():
    _require_web_dist()
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    return response.content


@pytest.mark.parametrize("path", ["/billing/success", "/billing/cancel"])
def test_billing_pages_serve_spa_shell(path):
    """The checkout flow redirects here; a direct GET must serve the
    SPA shell (main.py:180/184), identical to the marketing home."""
    home_bytes = _spa_home_bytes()
    response = client.get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert response.content == home_bytes


def test_favicon_served_when_present():
    _require_web_dist()
    assert (WEB_DIST / "favicon.svg").exists()
    response = client.get("/favicon.svg")
    assert response.status_code == 200
    assert "svg" in response.headers["content-type"]
    assert len(response.content) > 0


def test_favicon_missing_returns_404(tmp_path):
    """The present/absent branch (main.py:249-252): with a dist dir
    that has no favicon.svg, the route must 404 instead of 500ing.
    ``main.WEB_DIST`` is read at request time, so pointing it at an
    empty dir exercises the branch without touching the real dist."""
    _require_web_dist()
    orig = main_module.WEB_DIST
    try:
        main_module.WEB_DIST = tmp_path
        response = client.get("/favicon.svg")
    finally:
        main_module.WEB_DIST = orig
    assert response.status_code == 404


def test_ready_db_down_returns_503(api_client):  # noqa: F811
    """``/ready`` with a database that cannot answer SELECT 1 must be
    503 ``not_ready`` (main.py:141-143), not a 500."""

    class _BrokenDB:
        def execute(self, *args, **kwargs):
            raise RuntimeError("simulated database outage")

    app.dependency_overrides[get_db] = lambda: _BrokenDB()
    try:
        response = client.get("/ready")
    finally:
        app.dependency_overrides[get_db] = override_get_db
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready"}


def test_ready_ok_when_db_up(api_client):  # noqa: F811
    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_metrics_disabled_returns_404(api_client, monkeypatch):  # noqa: F811
    """``/metrics`` with ``METRICS_ENABLED=false`` must 404
    (main.py:152). The endpoint re-reads settings per request, so a
    cache clear after the env change is what flips it."""
    monkeypatch.setenv("METRICS_ENABLED", "false")
    clear_settings_cache()
    response = client.get("/metrics")
    assert response.status_code == 404


def test_metrics_enabled_by_default(api_client):  # noqa: F811
    # PR-B: enabled /metrics requires the admin key (disabled still
    # 404s above without one); the exposition itself is unchanged.
    response = client.get("/metrics", headers=ADMIN_HEADERS)
    assert response.status_code == 200
    assert "memorybridge_audit_write_failures_total" in response.text


def test_background_repair_failure_logs_and_startup_completes(api_client, monkeypatch, caplog):  # noqa: F811
    """The repair-failure path (main.py:54-55): if
    ``scripts.ensure_schema.repair`` raises during lifespan startup,
    the failure must be logged as ``background_schema_repair_failed``
    AND startup must still complete — a drifted DB must not prevent
    the server from coming up (repair is best-effort; /health answers
    while it runs). The repair runs in a daemon thread, so poll for
    the log line instead of assuming it lands before startup returns."""

    def _boom():
        raise RuntimeError("simulated schema repair failure")

    monkeypatch.setattr(ensure_schema_module, "repair", _boom)
    with caplog.at_level(logging.ERROR, logger="memorybridge.boot"):
        with TestClient(app):
            pass  # entering starts lifespan; exiting runs shutdown_audit()
        deadline = time.monotonic() + 5
        while (
            "background_schema_repair_failed" not in caplog.text
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
    assert "background_schema_repair_failed" in caplog.text
    # Startup completed despite the failure: the app still answers.
    assert client.get("/health").status_code == 200
