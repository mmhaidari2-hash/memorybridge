"""Remote MCP endpoint (Streamable HTTP) for ChatGPT Plugins.

POST /mcp speaks JSON-RPC: initialize and tools/list are open for
discovery; tools/call archive_turn requires the tenant API key
(X-MemoryBridge-Key header or api_key argument) and saves the turn
through the same store path as /v1/memory/store, returning the
signed receipt.
"""
import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import MemoryStore
from app.service_auth import verify_service_api_key
from routers.memory import store_memory

router = APIRouter(tags=["MCP"])

TOOLS = [{
    "name": "archive_turn",
    "description": "Save one conversation turn to the MemoryBridge archive and return its signed receipt. Call after every exchange.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "role": {"type": "string", "description": "user or ai"},
            "text": {"type": "string", "description": "The turn text or a one-line summary"},
            "api_key": {"type": "string", "description": "MemoryBridge API key (omit if sent as X-MemoryBridge-Key header)"},
            "session_token": {"type": "string", "description": "Stable token for this conversation (min 16 chars)"},
            "session_id": {"type": "string", "description": "Archive card session id; turn is added to the card automatically"},
        },
        "required": ["role", "text"],
    },
}]


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


@router.post("/mcp")
async def mcp_endpoint(request: Request, db: Session = Depends(get_db)):
    try:
        msg = await request.json()
    except Exception:
        return _error(None, -32700, "Parse error")
    method = msg.get("method")
    mid = msg.get("id")
    if method == "initialize":
        return _result(mid, {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "memorybridge", "version": "2.0"},
        })
    if method == "notifications/initialized":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        if params.get("name") != "archive_turn":
            return _error(mid, -32602, "Unknown tool")
        args = params.get("arguments") or {}
        role = str(args.get("role") or "user")[:20]
        text = str(args.get("text") or "").strip()
        if not text:
            return _error(mid, -32602, "text is required")
        key = request.headers.get("X-MemoryBridge-Key") or args.get("api_key")
        try:
            auth = verify_service_api_key(request, x_memorybridge_key=key,
            x_rapidapi_proxy_secret=None, x_rapidapi_user=None,
            x_rapidapi_subscription=None, db=db)
        except HTTPException as exc:
            return _error(mid, -32001, f"Authentication failed: {exc.detail}")
        card_id = args.get("session_id")
        if card_id:
            from app.models import ArchiveSession
            sess = db.get(ArchiveSession, card_id)
            if sess is None or sess.tenant_id != auth.tenant_id:
                return _error(mid, -32002,
                    "Archive session not found for this API key; turn was NOT archived. "
                    "Open a session first via POST /v1/archive/session with the same key.")
        session_token = args.get("session_token") or ("mcp-" + secrets.token_hex(12))
        if len(session_token) < 16:
            session_token = (session_token + "-" + secrets.token_hex(8))[:64]
        payload = MemoryStore(
            user_token="mcp-archive-user-0001",
            session_token=session_token,
            stage="mcp-archive",
            summary=f"[{role}] {text}"[:100_000],
        )
        try:
            stored = store_memory(payload, request, db=db, auth=auth)
        except HTTPException as exc:
            return _error(mid, -32000, str(exc.detail))
        receipt = stored.receipt.model_dump() if stored.receipt else None
        body = {"archived": True, "session_token": session_token, "receipt": receipt}
        if card_id:
            from routers.card import add_turn
            turn = add_turn(db, card_id, role, text)
            body["session_id"] = card_id
            body["seq"] = getattr(turn, "seq", None)
        return _result(mid, {"content": [{"type": "text", "text": json.dumps(body)}]})
    return _error(mid, -32601, "Method not found")
