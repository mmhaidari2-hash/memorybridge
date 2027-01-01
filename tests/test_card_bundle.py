"""Signed receipt bundle: download + keyless verify (31 Dec 2026)."""
import base64
import copy
import hashlib
import io
import json
import zipfile

from tests.conftest import api_client, client  # noqa: F401

USER_TEXT = "سلام عزیز، این متن کامل باید عیناً داخل بسته باشد — نه خلاصه."
AI_TEXT = "حتماً مهدی، متن کامل و عکس اصل با رسید امضاشده می‌آید."
PHOTO = b"\xff\xd8\xff\xe0" + b"original-photo-bytes" * 50


def _make_card(slug):
    r = client.post("/v1/billing/signup", json={
        "company_name": "Bundle Co", "slug": slug,
        "email": f"a@{slug}.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    h = {"X-MemoryBridge-Key": r.json()["api_key"]}
    sid = client.post("/v1/archive/session", json={"title": "Bundle test"},
                      headers=h).json()["session_id"]
    for role, text in [("user", USER_TEXT), ("ai", AI_TEXT)]:
        t = client.post(f"/v1/archive/{sid}/turn", headers=h,
                        json={"role": role, "text": text})
        assert t.status_code == 200, t.text
    p = client.post(f"/v1/archive/{sid}/photo", headers=h, json={
        "filename": "photo.jpg", "content_type": "image/jpeg",
        "data_b64": base64.b64encode(PHOTO).decode()})
    assert p.status_code == 200, p.text
    c = client.post(f"/v1/archive/{sid}/close", headers=h, json={})
    assert c.status_code == 200, c.text
    return sid, p.json()["photo_id"]


def test_receipt_signed_full_text_photo_hashes(api_client):
    sid, pid = _make_card("bundle-receipt")
    r = client.get(f"/card/{sid}/receipt.json")
    assert r.status_code == 200, r.text
    receipt = r.json()
    assert receipt["signed"] is True and receipt["signature"]
    assert receipt["key_id"].startswith("receipt-v")
    turns = receipt["manifest"]["turns"]
    assert [t["role"] for t in turns] == ["user", "ai"]
    assert turns[0]["text"] == USER_TEXT and turns[1]["text"] == AI_TEXT
    assert turns[0]["sha256"] == hashlib.sha256(USER_TEXT.encode()).hexdigest()
    photo = receipt["manifest"]["photos"][0]
    assert photo["photo_id"] == pid and photo["bytes"] == len(PHOTO)
    assert photo["sha256"] == hashlib.sha256(PHOTO).hexdigest()
    assert len(receipt["manifest_sha256"]) == 64


def test_bundle_zip_contains_text_photo_receipt(api_client):
    sid, pid = _make_card("bundle-zip")
    r = client.get(f"/card/{sid}/bundle.zip")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/zip")
    assert f"{sid}-bundle.zip" in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    names = z.namelist()
    assert names == ["conversation.txt", "conversation.json", "receipt.json",
                     f"photos/photo-{pid}.jpg"], names
    txt = z.read("conversation.txt").decode("utf-8")
    assert USER_TEXT in txt and AI_TEXT in txt and sid in txt
    assert z.read(f"photos/photo-{pid}.jpg") == PHOTO  # byte-identical
    receipt = json.loads(z.read("receipt.json"))
    manifest = json.loads(z.read("conversation.json"))
    assert receipt["manifest"] == manifest
    assert receipt["signed"] is True


def test_verify_valid_then_tamper_variants(api_client):
    sid, _ = _make_card("bundle-verify")
    receipt = client.get(f"/card/{sid}/receipt.json").json()
    # No body: verify current card. Supplied genuine receipt: also valid.
    for body in (None, {"receipt": receipt}):
        v = client.post(f"/card/{sid}/verify", json=body) if body \
            else client.post(f"/card/{sid}/verify")
        assert v.status_code == 200, v.text
        assert v.json()["valid"] is True, v.json()
        assert v.json()["tampered"] is False
        assert v.json()["signature_valid"] is True
    # Tampered turn text -> tampered.
    bad = copy.deepcopy(receipt)
    bad["manifest"]["turns"][0]["text"] = "متن دست‌کاری‌شده"
    v = client.post(f"/card/{sid}/verify", json={"receipt": bad}).json()
    assert v["valid"] is False and v["tampered"] is True
    assert v["content_match"] is False
    # Tampered photo hash -> tampered.
    bad = copy.deepcopy(receipt)
    bad["manifest"]["photos"][0]["sha256"] = "0" * 64
    v = client.post(f"/card/{sid}/verify", json={"receipt": bad}).json()
    assert v["valid"] is False and v["content_match"] is False
    # Flipped signature digit -> content matches, signature fails.
    bad = copy.deepcopy(receipt)
    bad["signature"] = ("0" if bad["signature"][0] != "0" else "1") \
        + bad["signature"][1:]
    v = client.post(f"/card/{sid}/verify", json={"receipt": bad}).json()
    assert v["valid"] is False and v["content_match"] is True
    assert v["signature_valid"] is False
    # Receipt of another session replayed here -> tampered.
    other_sid, _ = _make_card("bundle-other")
    other = client.get(f"/card/{other_sid}/receipt.json").json()
    v = client.post(f"/card/{sid}/verify", json={"receipt": other}).json()
    assert v["valid"] is False and v["tampered"] is True


def test_bundle_missing_card_404_and_card_links(api_client):
    sid, _ = _make_card("bundle-links")
    card = client.get(f"/card/{sid}")
    assert f"/card/{sid}/bundle.zip" in card.text
    assert f"/card/{sid}/receipt.json" in card.text
    for path in ("/card/mb-session-nope/receipt.json",
                 "/card/mb-session-nope/bundle.zip"):
        assert client.get(path).status_code == 404
    assert client.post("/card/mb-session-nope/verify").status_code == 404
