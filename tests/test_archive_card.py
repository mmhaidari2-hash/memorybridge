import base64
import os
from tests.conftest import api_client, client  # noqa: F401

def test_card_full_text_photo_and_mcp_auto_capture(api_client):
    r = client.post("/v1/billing/signup", json={
        "company_name": "Card Co", "slug": "card-co",
        "email": "a@card.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    key = r.json()["api_key"]
    h = {"X-MemoryBridge-Key": key}
    s = client.post("/v1/archive/session", json={"title": "Mahdi test"}, headers=h)
    assert s.status_code == 200, s.text
    sid = s.json()["session_id"]
    # automatic capture path: MCP archive_turn with session_id, no manual step
    for role, text in [("user", "سلام، این متن کامل گفتگوست و باید عیناً بیاید."),
                       ("ai", "حتماً عزیز، کامل ثبت شد.")]:
        m = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "archive_turn",
                       "arguments": {"role": role, "text": text, "session_id": sid}}}, headers=h)
        assert m.status_code == 200, m.text
    photo = b"\xff\xd8\xff\xe0" + b"fake-jpeg-bytes"
    p = client.post(f"/v1/archive/{sid}/photo", headers=h, json={
        "filename": "photo.jpg", "content_type": "image/jpeg",
        "data_b64": base64.b64encode(photo).decode()})
    assert p.status_code == 200, p.text
    card = client.get(f"/card/{sid}")
    assert card.status_code == 200
    assert sid in card.text
    assert "این متن کامل گفتگوست" in card.text
    assert "کامل ثبت شد" in card.text
    assert f"/card/{sid}/photo/" in card.text
    img = client.get(f"/card/{sid}/photo/{p.json()['photo_id']}")
    assert img.status_code == 200 and img.content == photo


def test_card_real_size_photo_upload(api_client):
    """Regression: a realistic >200KB phone photo must not get 413."""
    r = client.post("/v1/billing/signup", json={
        "company_name": "Photo Co", "slug": "photo-co",
        "email": "a@photo.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    h = {"X-MemoryBridge-Key": r.json()["api_key"]}
    sid = client.post("/v1/archive/session", json={"title": "photo"},
                      headers=h).json()["session_id"]
    photo = b"\xff\xd8\xff\xe0" + os.urandom(300_000)
    assert len(photo) > 200_000
    p = client.post(f"/v1/archive/{sid}/photo", headers=h, json={
        "filename": "phone.jpg", "content_type": "image/jpeg",
        "data_b64": base64.b64encode(photo).decode()})
    assert p.status_code == 200, p.text
    img = client.get(f"/card/{sid}/photo/{p.json()['photo_id']}")
    assert img.status_code == 200 and img.content == photo


def test_mcp_unknown_session_errors_never_silent_archive(api_client):
    """Regression: unknown/mismatched session must error, not archived:true."""
    r = client.post("/v1/billing/signup", json={
        "company_name": "Sess Co", "slug": "sess-co",
        "email": "a@sess.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    h = {"X-MemoryBridge-Key": r.json()["api_key"]}
    m = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "archive_turn",
                   "arguments": {"role": "user", "text": "نباید ساکت ذخیره شود",
                                 "session_id": "mb-session-doesnotexist"}}}, headers=h)
    assert m.status_code == 200, m.text
    body = m.json()
    assert "error" in body, body
    assert "NOT archived" in body["error"]["message"]
    assert client.get("/card/mb-session-doesnotexist").status_code == 404
