"""M5 polish regression tests (hard-test round 2, F-R2-5).

The SPA's legal/status pages existed only as hash-views (#/terms etc.),
so a direct GET on the pathname 404'd. The server now serves the SPA
shell for the real page URLs, plus a real robots.txt and sitemap.xml
(not the SPA shell — serving HTML for those is wrong for crawlers).

Tests that need the built site skip when web/dist is absent, following
the skip pattern in tests/test_security_headers.py. The negative checks
(unknown path 404, /v1 JSON, /docs) run with or without web/dist.
"""

import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests.conftest import client

WEB_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"

SPA_PAGE_PATHS = [
    "/terms",
    "/privacy",
    "/security",
    "/status",
    "/quickstart",
    "/dashboard",
    "/signin",
    "/login",
    "/verify",
]
# PR-G (frontend + SEO hardening): the sitemap lists real content
# pages only. /quickstart and /dashboard are the landing page
# scrolled to a section (duplicate content), /signin and /login are
# the landing page with the sign-in sheet open — all four are still
# served by the SPA fallback (SPA_PAGE_PATHS above) but no longer
# advertised to crawlers. /docs stays: it is the real API reference.
SITEMAP_PAGE_PATHS = [
    "/",
    "/terms",
    "/privacy",
    "/security",
    "/status",
    "/verify",
    "/docs",
]

SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def _require_web_dist():
    if not WEB_DIST.exists():
        pytest.skip("web/dist not built in this environment")


def _spa_home_bytes():
    _require_web_dist()
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    return response.content


@pytest.mark.parametrize("path", SPA_PAGE_PATHS)
def test_spa_page_paths_serve_same_shell_as_home(path):
    home_bytes = _spa_home_bytes()
    response = client.get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert response.content == home_bytes


def test_robots_txt_is_real_robots_txt_not_spa():
    _require_web_dist()
    response = client.get("/robots.txt")
    assert response.status_code == 200
    assert "text/plain" in response.headers["content-type"]
    assert "User-agent" in response.text
    assert "Sitemap:" in response.text
    assert "/sitemap.xml" in response.text
    assert "<!doctype html" not in response.text.lower()


def test_robots_txt_sitemap_url_is_absolute():
    # PR-G: the Sitemap directive must be an absolute URL built from
    # PUBLIC_BASE_URL — crawlers ignore a relative "/sitemap.xml".
    _require_web_dist()
    from app.config import get_settings

    response = client.get("/robots.txt")
    assert response.status_code == 200
    sitemap_lines = [
        line for line in response.text.splitlines() if line.startswith("Sitemap:")
    ]
    assert len(sitemap_lines) == 1
    sitemap_url = sitemap_lines[0].removeprefix("Sitemap:").strip()
    parsed = urlparse(sitemap_url)
    assert parsed.scheme in ("http", "https")
    assert parsed.netloc
    assert parsed.path == "/sitemap.xml"
    expected = f"{get_settings().public_base_url.rstrip('/')}/sitemap.xml"
    assert sitemap_url == expected


def test_sitemap_xml_is_valid_xml_listing_public_pages():
    _require_web_dist()
    response = client.get("/sitemap.xml")
    assert response.status_code == 200
    assert "application/xml" in response.headers["content-type"]
    assert "<!doctype html" not in response.text.lower()
    root = ET.fromstring(response.text)
    assert root.tag == f"{{{SITEMAP_NS}}}urlset"
    locs = [
        loc.text
        for loc in root.iter(f"{{{SITEMAP_NS}}}loc")
    ]
    assert locs, "expected at least one <loc> in the sitemap"
    # A real sitemap needs absolute URLs in <loc>.
    assert all(urlparse(loc).scheme in ("http", "https") for loc in locs)
    assert {urlparse(loc).path for loc in locs} == set(SITEMAP_PAGE_PATHS)
    # PR-G: landing-page scroll targets and sign-in shells are served
    # by the SPA fallback but must not be advertised to crawlers.
    listed = {urlparse(loc).path for loc in locs}
    assert listed.isdisjoint({"/quickstart", "/dashboard", "/signin", "/login"})


def test_unknown_path_still_404s_with_json_detail():
    response = client.get("/nonexistent-xyz")
    assert response.status_code == 404
    assert response.json() == {"detail": "Not Found"}


def test_v1_billing_config_still_returns_json():
    response = client.get("/v1/billing/config")
    assert response.status_code == 200
    assert "application/json" in response.headers["content-type"]


def test_docs_still_200():
    response = client.get("/docs")
    assert response.status_code == 200
