"""Brutal trust tests: the 3 weaknesses found 26 Dec 2026 must stay fixed.

1. empty/corrupt/non-image photo accepted -> reject
2. ~10MB photo broke connection -> clean 413 (and a just-under-10MB
   real photo must still succeed: base64 body is ~13.3MB)
3. invalid role / empty turn / turn after close accepted -> reject
"""
import base64
import os

from tests.conftest import api_client, client  # noqa: F401

JPEG = b"\xff\xd8\xff\xe0" + b"jpeg-body"
PNG = b"\x89PNG\r\n\x1a\n" + b"png-body"


def _session(slug):
    r = client.post("/v1/billing/signup", json={
        "company_name": "Trust Co", "slug": slug,
        "email": f"a@{slug}.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    h = {"X-MemoryBridge-Key": r.json()["api_key"]}
    sid = client.post("/v1/archive/session", json={"title": "trust"},
                      headers=h).json()["session_id"]
    return h, sid


def _photo(h, sid, raw, ctype="image/jpeg"):
    return client.post(f"/v1/archive/{sid}/photo", headers=h, json={
        "filename": "p.jpg", "content_type": ctype,
        "data_b64": base64.b64encode(raw).decode()})


def test_photo_validation(api_client):
    h, sid = _session("trust-photo")
    assert _photo(h, sid, b"").status_code == 422            # empty
    assert _photo(h, sid, b"not an image at all").status_code == 415
    assert _photo(h, sid, b"%PDF-1.4 fake").status_code == 415   # non-image
    assert _photo(h, sid, b"\x00" * 5000).status_code == 415     # corrupt
    bad = client.post(f"/v1/archive/{sid}/photo", headers=h, json={
        "filename": "p.jpg", "content_type": "image/jpeg",
        "data_b64": "!!!not-base64!!!"})
    assert bad.status_code == 422, bad.text                  # bad b64, not 500
    ok = _photo(h, sid, JPEG)
    assert ok.status_code == 200, ok.text
    # claimed type is ignored; magic bytes decide what the card serves
    ok2 = _photo(h, sid, PNG, ctype="image/jpeg")
    assert ok2.status_code == 200, ok2.text
    img = client.get(f"/card/{sid}/photo/{ok2.json()['photo_id']}")
    assert img.headers["content-type"].startswith("image/png")
    assert img.content == PNG


def test_photo_size_clean_413(api_client):
    h, sid = _session("trust-size")
    big = b"\xff\xd8\xff\xe0" + os.urandom(10 * 1024 * 1024)  # just over 10MB
    r = _photo(h, sid, big)
    assert r.status_code == 413, r.status_code
    assert "NOT archived" in r.json()["detail"]
    huge = b"\xff\xd8\xff\xe0" + os.urandom(12 * 1024 * 1024)
    r2 = _photo(h, sid, huge)
    assert r2.status_code == 413, r2.status_code
    under = b"\xff\xd8\xff\xe0" + os.urandom(9 * 1024 * 1024)  # real big photo
    r3 = _photo(h, sid, under)
    assert r3.status_code == 200, r3.text
    img = client.get(f"/card/{sid}/photo/{r3.json()['photo_id']}")
    assert img.content == under


def test_turn_validation_and_close(api_client):
    h, sid = _session("trust-turn")
    t = lambda role, text: client.post(
        f"/v1/archive/{sid}/turn", headers=h, json={"role": role, "text": text})
    assert t("hacker", "سلام").status_code == 422
    assert t("", "سلام").status_code == 422
    assert t("user", "").status_code == 422
    assert t("user", "   \n ").status_code == 422
    assert t("user", "متن واقعی").status_code == 200
    assert t("assistant", "پاسخ واقعی").status_code == 200
    assert client.post(f"/v1/archive/{sid}/close", headers=h,
                       json={}).status_code == 200
    assert t("user", "بعد از بستن").status_code == 409
    assert _photo(h, sid, JPEG).status_code == 409
    card = client.get(f"/card/{sid}")
    assert "متن واقعی" in card.text and "بعد از بستن" not in card.text
    assert "hacker" not in card.text


def test_mcp_role_and_closed_session(api_client):
    h, sid = _session("trust-mcp")
    def mcp(role, text, session=sid):
        return client.post("/mcp", headers=h, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "archive_turn", "arguments": {
                "role": role, "text": text, "session_id": session}}})
    r = mcp("hacker", "سلام")
    assert "NOT archived" in r.json()["error"]["message"]
    assert "NOT archived" in mcp("user", "  ").json()["error"]["message"]
    assert "result" in mcp("user", "سلام واقعی").json()
    client.post(f"/v1/archive/{sid}/close", headers=h, json={})
    r2 = mcp("user", "بعد از بستن")
    assert "NOT archived" in r2.json()["error"]["message"]
    card = client.get(f"/card/{sid}")
    assert "سلام واقعی" in card.text and "بعد از بستن" not in card.text
