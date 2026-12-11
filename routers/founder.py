"""Founder key-delivery page + claim endpoint.

The claim link carries its single-use token in the URL fragment
(``/founder-claim#<token>``), so the token never reaches server logs.
The page's script posts the token to ``POST /v1/founder/claim`` and
renders the issued API key + recovery codes exactly once. Every
failure — unknown, expired, or already-claimed token — returns the
identical 404, so the endpoint is not an oracle.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.auth_rate_limit import auth_fail_limiter, client_ip
from app.database import get_db
from app.founder import claim_key
from app.rate_limit import rate_limiter
from app.schemas import FounderClaimRequest, FounderClaimResponse

logger = logging.getLogger("memorybridge.founder")

router = APIRouter(tags=["Founder"])

_CLAIM_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>MemoryBridge — founder key delivery</title>
<link rel="stylesheet" href="/founder-claim.css">
</head>
<body>
<main>
<h1>MemoryBridge founder key delivery</h1>
<p id="status">Claiming your one-time key…</p>
<section id="result" hidden>
<p><strong>Save these now — this page shows them exactly once.</strong>
Store the API key in your secure vault and the recovery codes in your
password manager. Anyone holding the API key can use this tenant.</p>
<h2>API key</h2>
<pre id="api-key"></pre>
<button id="copy-key" type="button">Copy API key</button>
<h2>Key ID</h2>
<pre id="key-id"></pre>
<h2>Recovery codes (one-time use each)</h2>
<pre id="recovery-codes"></pre>
<button id="copy-codes" type="button">Copy recovery codes</button>
<p>Tenant: <span id="slug"></span></p>
</section>
</main>
<script src="/founder-claim.js" defer></script>
</body>
</html>
"""

_CLAIM_CSS = """body { font-family: system-ui, sans-serif; margin: 2rem auto; max-width: 42rem; padding: 0 1rem; line-height: 1.5; }
pre { background: #111; color: #eee; padding: 0.75rem; overflow-x: auto; border-radius: 0.375rem; }
button { margin: 0.25rem 0 1rem; padding: 0.5rem 1rem; }
"""

_CLAIM_JS = """"use strict";
(function () {
  var statusEl = document.getElementById("status");
  function fail() {
    statusEl.textContent = "This delivery link is invalid or has expired. Ask for a fresh link.";
  }
  var token = window.location.hash.replace(/^#/, "");
  if (!token) { fail(); return; }
  fetch("/v1/founder/claim", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token: token })
  }).then(function (resp) {
    if (!resp.ok) { fail(); return null; }
    return resp.json();
  }).then(function (data) {
    if (!data) { return; }
    document.getElementById("api-key").textContent = data.api_key;
    document.getElementById("key-id").textContent = data.key_id;
    document.getElementById("recovery-codes").textContent = data.recovery_codes.join("\\n");
    document.getElementById("slug").textContent = data.slug;
    document.getElementById("result").hidden = false;
    statusEl.textContent = "Key issued. Save it now — it will not be shown again.";
    function wire(id, text) {
      document.getElementById(id).addEventListener("click", function () {
        if (navigator.clipboard) { navigator.clipboard.writeText(text); }
      });
    }
    wire("copy-key", data.api_key);
    wire("copy-codes", data.recovery_codes.join("\\n"));
  }).catch(fail);
})();
"""


@router.get("/founder-claim", response_class=HTMLResponse, include_in_schema=False)
def founder_claim_page() -> HTMLResponse:
    return HTMLResponse(_CLAIM_PAGE)


@router.get("/founder-claim.css", include_in_schema=False)
def founder_claim_css() -> PlainTextResponse:
    return PlainTextResponse(_CLAIM_CSS, media_type="text/css")


@router.get("/founder-claim.js", include_in_schema=False)
def founder_claim_js() -> PlainTextResponse:
    return PlainTextResponse(_CLAIM_JS, media_type="application/javascript")


@router.post("/v1/founder/claim", response_model=FounderClaimResponse)
def founder_claim(
    payload: FounderClaimRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    ip = client_ip(request)
    auth_fail_limiter.check(ip)
    rate_limiter.check(f"founder-claim:{ip}")
    issued = claim_key(db, payload.token)
    if issued is None:
        db.rollback()
        auth_fail_limiter.record(ip)
        logger.warning("founder_claim_failed")
        raise HTTPException(status_code=404, detail="Claim not found")
    db.commit()
    return FounderClaimResponse(**issued)
