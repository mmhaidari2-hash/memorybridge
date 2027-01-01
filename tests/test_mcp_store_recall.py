"""Hard tests: MCP store_memory / recall_memory (29 Dec 2026).

The live MCP endpoint exposed only archive_turn — a customer could
write but never read back. These tests prove store+recall over MCP
with the same signed receipt as REST, tenant isolation, and explicit
NOT-stored errors. Local only; live claim needs merge + live retest.
"""
import json

from tests.conftest import api_client, client  # noqa: F401


def _key(slug):
    r = client.post("/v1/billing/signup", json={
        "company_name": "MCP Co", "slug": slug,
        "email": f"a@{slug}.co", "plan_code": "free"})
    assert r.status_code == 201, r.text
    return {"X-MemoryBridge-Key": r.json()["api_key"]}


def _call(name, args, headers=None, mid=1):
    return client.post("/mcp", headers=headers or {}, json={
        "jsonrpc": "2.0", "id": mid, "method": "tools/call",
        "params": {"name": name, "arguments": args}})


def _body(resp):
    return json.loads(resp.json()["result"]["content"][0]["text"])


def test_tools_list_exposes_store_and_recall(api_client):
    r = client.post("/mcp", json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
    names = [t["name"] for t in r.json()["result"]["tools"]]
    assert names == ["archive_turn", "store_memory", "recall_memory"]
    for tool in r.json()["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"


def test_store_then_recall_exact_with_receipt(api_client):
    h = _key("mcp-store-recall")
    summary = "مهدی گفت: حافظهٔ دقیق با رسید امضاشده — exact memory, FA+EN."
    r = _call("store_memory", {"summary": summary, "stage": "fact"}, h)
    assert "result" in r.json(), r.text
    stored = _body(r)
    assert stored["stored"] is True
    assert stored["summary"] == summary
    assert stored["stage"] == "fact"
    assert len(stored["session_token"]) >= 16
    receipt = stored["receipt"]
    assert receipt and len(receipt["content_sha256"]) == 64
    assert receipt["signature"] and receipt["key_id"]

    r2 = _call("recall_memory",
               {"session_token": stored["session_token"]}, h)
    recalled = _body(r2)
    assert recalled["recalled"] is True
    assert recalled["summary"] == summary          # exact, not summary-of-summary
    assert recalled["receipt"] == receipt          # same signed receipt
    assert recalled["receipt_status"] == "present"


def test_store_recall_with_explicit_tokens(api_client):
    h = _key("mcp-explicit")
    args = {"summary": "explicit tokens", "user_token": "user-token-00000001",
            "session_token": "session-token-000001"}
    stored = _body(_call("store_memory", args, h))
    assert stored["session_token"] == "session-token-000001"
    recalled = _body(_call("recall_memory", {
        "user_token": "user-token-00000001",
        "session_token": "session-token-000001"}, h))
    assert recalled["summary"] == "explicit tokens"
    # wrong user_token: generic not found, no leak
    r = _call("recall_memory", {
        "user_token": "user-token-99999999",
        "session_token": "session-token-000001"}, h)
    assert "not found" in r.json()["error"]["message"].lower()


def test_tenant_isolation(api_client):
    h1, h2 = _key("mcp-tenant-a"), _key("mcp-tenant-b")
    stored = _body(_call("store_memory", {"summary": "tenant A secret"}, h1))
    r = _call("recall_memory",
              {"session_token": stored["session_token"]}, h2)
    assert "error" in r.json()
    assert "secret" not in r.text


def test_store_validation_not_stored(api_client):
    h = _key("mcp-validate")
    for args in ({}, {"summary": ""}, {"summary": "   "},
                 {"summary": "x" * 100_001},
                 {"summary": "ok", "user_token": "short"},
                 {"summary": "ok", "session_token": "short"},
                 {"summary": "ok", "stage": "s" * 101}):
        r = _call("store_memory", args, h)
        assert "NOT stored" in r.json()["error"]["message"], args
    # nothing was stored under the default user: recall of a fresh
    # token still 404s generically
    r = _call("recall_memory", {"session_token": "never-stored-000000"}, h)
    assert "not found" in r.json()["error"]["message"].lower()


def test_recall_validation_and_auth(api_client):
    h = _key("mcp-auth")
    for args in ({}, {"session_token": "short"},
                 {"session_token": "valid-token-0000000", "user_token": "x"}):
        r = _call("recall_memory", args, h)
        assert "error" in r.json(), args
    # no key / bad key: auth error, nothing stored
    r = _call("store_memory", {"summary": "no key"})
    assert "Authentication failed" in r.json()["error"]["message"]
    r = _call("store_memory", {"summary": "bad key"},
              {"X-MemoryBridge-Key": "mb_wrong_key_value"})
    assert "Authentication failed" in r.json()["error"]["message"]
    r = _call("recall_memory", {"session_token": "valid-token-0000000"})
    assert "Authentication failed" in r.json()["error"]["message"]


def test_api_key_argument_and_duplicate_session(api_client):
    h = _key("mcp-apikey-arg")
    key = h["X-MemoryBridge-Key"]
    stored = _body(_call("store_memory", {
        "summary": "via api_key arg", "api_key": key,
        "session_token": "dup-session-00000001"}))
    assert stored["stored"] is True
    # same session_token again: explicit error, original intact
    r = _call("store_memory", {
        "summary": "overwrite attempt", "api_key": key,
        "session_token": "dup-session-00000001"})
    assert "NOT stored" in r.json()["error"]["message"]
    recalled = _body(_call("recall_memory", {
        "session_token": "dup-session-00000001", "api_key": key}))
    assert recalled["summary"] == "via api_key arg"


def test_archive_turn_still_works(api_client):
    h = _key("mcp-archive-still")
    r = _call("archive_turn", {"role": "user", "text": "سلام هنوز کار می‌کند"}, h)
    body = _body(r)
    assert body["archived"] is True and body["receipt"]
    r = _call("unknown_tool", {}, h)
    assert r.json()["error"]["message"] == "Unknown tool"
