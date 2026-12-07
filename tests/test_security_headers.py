"""S7 regression tests (hard-test round 2, F9): strict CSP + HSTS.

Asserts the Content-Security-Policy and Strict-Transport-Security
headers on the SPA, the API, /health, /openapi.json, /metrics and the
API-docs pages. The strict policy must never contain 'unsafe-inline' /
'unsafe-eval'; the docs pages (/docs, /redoc) deliberately get the
separate relaxed DOCS_CSP (see app/http_security.py) because FastAPI's
generated Swagger UI / ReDoc pages load CDN assets and inline script.
"""

from pathlib import Path

import pytest

from app.http_security import DOCS_CSP, HSTS, STRICT_CSP
from tests.conftest import ADMIN_HEADERS, client

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"

STRICT_PATHS = ["/", "/health", "/openapi.json", "/v1/billing/config", "/metrics"]
DOCS_PATHS = ["/docs", "/redoc"]


def _assert_base_security_headers(response):
    # The five pre-existing headers (F9 baseline) must stay present.
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert (
        response.headers["permissions-policy"]
        == "camera=(), microphone=(), geolocation=()"
    )
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", STRICT_PATHS)
def test_strict_csp_and_hsts_on_app_routes(path):
    # PR-B: /metrics requires the admin key; its headers are checked
    # on the authenticated 200 exactly as before.
    headers = ADMIN_HEADERS if path == "/metrics" else {}
    response = client.get(path, headers=headers)
    assert response.status_code == 200
    _assert_base_security_headers(response)
    assert response.headers["content-security-policy"] == STRICT_CSP
    assert response.headers["strict-transport-security"] == HSTS


def test_strict_csp_has_no_unsafe_inline_or_eval():
    assert "'unsafe-inline'" not in STRICT_CSP
    assert "'unsafe-eval'" not in STRICT_CSP
    assert "frame-ancestors 'none'" in STRICT_CSP
    # frame-ancestors 'none' must agree with X-Frame-Options: DENY.
    assert "object-src 'none'" in STRICT_CSP
    assert "base-uri 'self'" in STRICT_CSP
    assert "form-action 'none'" in STRICT_CSP


@pytest.mark.parametrize("path", DOCS_PATHS)
def test_docs_pages_get_relaxed_docs_csp_not_strict(path):
    response = client.get(path)
    assert response.status_code == 200
    _assert_base_security_headers(response)
    assert response.headers["content-security-policy"] == DOCS_CSP
    assert response.headers["content-security-policy"] != STRICT_CSP
    assert response.headers["strict-transport-security"] == HSTS
    # Docs policy stays locked down where it can: no framing, no plugins.
    assert "frame-ancestors 'none'" in DOCS_CSP
    assert "object-src 'none'" in DOCS_CSP
    assert "base-uri 'self'" in DOCS_CSP


def test_docs_csp_allows_swagger_cdn_and_inline_init():
    # What the relaxed policy exists for: Swagger UI's CDN bundle and its
    # inline SwaggerUIBundle(...) init script, and ReDoc's CDN bundle.
    assert "https://cdn.jsdelivr.net" in DOCS_CSP
    assert "'unsafe-inline'" in DOCS_CSP
    # Found by a real browser load of /redoc with the ReDoc 2.0.0 bundle:
    # ReDoc builds its search worker from a blob: URL and loads its logo
    # from cdn.redoc.ly — both were CSP-blocked before these allowances.
    assert "worker-src 'self' blob:" in DOCS_CSP
    assert "https://cdn.redoc.ly" in DOCS_CSP


def test_static_asset_bundle_gets_strict_csp():
    assets_dir = WEB_DIST / "assets"
    if not WEB_DIST.exists() or not assets_dir.exists():
        pytest.skip("web/dist not built in this environment")
    js_bundles = sorted(assets_dir.glob("*.js"))
    assert js_bundles, "expected a built JS bundle under web/dist/assets"
    response = client.get(f"/assets/{js_bundles[0].name}")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == STRICT_CSP
    assert response.headers["strict-transport-security"] == HSTS


def test_spa_home_serves_html_under_strict_csp():
    if not WEB_DIST.exists():
        pytest.skip("web/dist not built in this environment")
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert response.headers["content-security-policy"] == STRICT_CSP
