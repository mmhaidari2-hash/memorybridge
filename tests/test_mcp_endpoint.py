from tests.conftest import SERVICE_HEADERS

def rpc(api_client, method, params=None, headers=None):
    return api_client.post("/mcp", json={"jsonrpc":"2.0","id":1,"method":method,"params":params or {}}, headers=headers or {})

def test_mcp_initialize_and_list(api_client):
    r = rpc(api_client, "initialize"); assert r.status_code == 200
    assert r.json()["result"]["serverInfo"]["name"] == "memorybridge"
    r = rpc(api_client, "tools/list")
    assert [t["name"] for t in r.json()["result"]["tools"]] == ["archive_turn"]

def test_mcp_archive_turn_requires_key(api_client):
    r = rpc(api_client, "tools/call", {"name":"archive_turn","arguments":{"role":"user","text":"hi"}})
    assert "error" in r.json()

def test_mcp_archive_turn_stores_with_receipt(api_client):
    r = rpc(api_client, "tools/call",
            {"name":"archive_turn","arguments":{"role":"user","text":"hello archive","session_token":"mcp-test-session-0001"}},
            headers=SERVICE_HEADERS)
    assert r.status_code == 200, r.text
    import json
    body = json.loads(r.json()["result"]["content"][0]["text"])
    assert body["archived"] is True and body["receipt"]["signature"]
