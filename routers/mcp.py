"""Remote MCP endpoint (Streamable HTTP) for ChatGPT Plugins / MCPize.

POST /mcp speaks JSON-RPC: initialize and tools/list are open for
discovery; tools/call requires the tenant API key
(X-MemoryBridge-Key header or api_key argument).

Tools:
- archive_turn: save one conversation turn (optionally onto an
  archive card), returning the signed receipt.
- store_memory: store a memory summary through the same path as
  POST /v1/memory/store, returning session_token + signed receipt.
- recall_memory: read a stored memory back through the same path as
  POST /v1/memory/recall, returning the exact summary + its receipt.

Store and recall share the REST metering, encryption, audit and
receipt code — there is no second, weaker MCP-only implementation.
"""
import json
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas import MemoryRecall, MemoryStore
from app.service_auth import verify_service_api_key
from routers.memory import recall_memory, store_memory

router = APIRouter(tags=["MCP"])

# Default MCP user when the caller does not supply user_token. The
# same default is used by store and recall, so a memory stored with
# no user_token can be recalled with no user_token.
DEFAULT_USER_TOKEN = "mcp-archive-user-0001"

_API_KEY_PROP = {
    "type": "string",
    "description": "MemoryBridge API key (omit if sent as X-MemoryBridge-Key header)",
}
_USER_TOKEN_PROP = {
    "type": "string",
    "description": "Stable token for the end user this memory belongs to (16-256 chars; omit to use the default MCP user)",
}
_SESSION_TOKEN_PROP = {
    "type": "string",
    "description": "Stable token identifying this memory/session (16-256 chars)",
}

TOOLS = [
    {
        "name": "archive_turn",
        "description": "Save one conversation turn to the MemoryBridge archive and return its signed receipt. Call after every exchange.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "user or ai"},
                "text": {"type": "string", "description": "The turn text or a one-line summary"},
                "api_key": _API_KEY_PROP,
                "session_token": {"type": "string", "description": "Stable token for this conversation (min 16 chars)"},
                "session_id": {"type": "string", "description": "Archive card session id; turn is added to the card automatically"},
            },
            "required": ["role", "text"],
        },
    },
    {
        "name": "store_memory",
        "description": "Store a memory and return its session_token plus a signed receipt proving exactly what was stored. Keep the session_token to recall it later.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "The memory text to store (1-100000 chars)"},
                "user_token": _USER_TOKEN_PROP,
                "session_token": _SESSION_TOKEN_PROP,
                "stage": {"type": "string", "description": "Optional stage label (max 100 chars)"},
                "api_key": _API_KEY_PROP,
            },
            "required": ["summary"],
        },
    },
    {
        "name": "recall_memory",
        "description": "Recall a previously stored memory by session_token, returning the exact stored summary and its signed receipt.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_token": _SESSION_TOKEN_PROP,
                "user_token": _USER_TOKEN_PROP,
                "api_key": _API_KEY_PROP,
            },
            "required": ["session_token"],
        },
    },
]


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _text_result(mid, body):
    return _result(mid, {"content": [{"type": "text", "text": json.dumps(body)}]})


def _authenticate(request, args, db):
    """(auth, None) or (None, HTTPException) — same check for every tool."""
    key = request.headers.get("X-MemoryBridge-Key") or args.get("api_key")
    try:
        auth = verify_service_api_key(
            request, x_memorybridge_key=key,
            x_rapidapi_proxy_secret=None, x_rapidapi_user=None,
            x_rapidapi_subscription=None, db=db)
    except HTTPException as exc:
        return None, exc
    return auth, None


def _valid_token(value):
    return isinstance(value, str) and 16 <= len(value) <= 256


def _user_token(args):
    """(token, error_message). Omitted -> default; supplied -> validated."""
    token = args.get("user_token")
    if token is None:
        return DEFAULT_USER_TOKEN, None
    if not _valid_token(token):
        return None, "user_token must be 16-256 chars"
    return token, None


def _call_store(mid, args, request, db):
    summary = args.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return _error(mid, -32602, "summary is required; memory was NOT stored")
    if len(summary) > 100_000:
        return _error(mid, -32602,
                      "summary exceeds 100000 chars; memory was NOT stored")
    user_token, err = _user_token(args)
    if err:
        return _error(mid, -32602, f"{err}; memory was NOT stored")
    session_token = args.get("session_token")
    if session_token is not None and not _valid_token(session_token):
        return _error(mid, -32602,
                      "session_token must be 16-256 chars; memory was NOT stored")
    stage = args.get("stage")
    if stage is not None and (not isinstance(stage, str) or len(stage) > 100):
        return _error(mid, -32602,
                      "stage must be a string of max 100 chars; memory was NOT stored")
    auth, exc = _authenticate(request, args, db)
    if exc is not None:
        return _error(mid, -32001, f"Authentication failed: {exc.detail}")
    payload = MemoryStore(
        user_token=user_token,
        session_token=session_token,
        stage=stage,
        summary=summary,
    )
    try:
        stored = store_memory(payload, request, db=db, auth=auth)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail)
        return _error(mid, -32000, f"{detail}; memory was NOT stored")
    return _text_result(mid, {
        "stored": True,
        "session_token": stored.session_token,
        "stage": stored.stage,
        "summary": stored.summary,
        "receipt": stored.receipt.model_dump() if stored.receipt else None,
        "receipt_status": stored.receipt_status,
    })


def _call_recall(mid, args, request, db):
    session_token = args.get("session_token")
    if not _valid_token(session_token):
        return _error(mid, -32602,
                      "session_token (16-256 chars) is required; nothing was recalled")
    user_token, err = _user_token(args)
    if err:
        return _error(mid, -32602, f"{err}; nothing was recalled")
    auth, exc = _authenticate(request, args, db)
    if exc is not None:
        return _error(mid, -32001, f"Authentication failed: {exc.detail}")
    payload = MemoryRecall(user_token=user_token, session_token=session_token)
    try:
        recalled = recall_memory(payload, request, db=db, auth=auth)
    except HTTPException as exc:
        # Generic not-found stays generic: never reveal whether the
        # token exists under another tenant/user.
        detail = exc.detail if isinstance(exc.detail, str) else json.dumps(exc.detail)
        return _error(mid, -32000, detail)
    return _text_result(mid, {
        "recalled": True,
        "session_token": recalled.session_token,
        "stage": recalled.stage,
        "summary": recalled.summary,
        "receipt": recalled.receipt.model_dump() if recalled.receipt else None,
        "receipt_status": recalled.receipt_status,
    })


def _call_archive_turn(mid, args, request, db):
    from routers.card import normalize_role
    role = normalize_role(args.get("role") or "user")
    if role is None:
        return _error(mid, -32602,
            "role must be 'user' or 'ai'; turn was NOT archived")
    text = str(args.get("text") or "").strip()
    if not text:
        return _error(mid, -32602, "text is required; turn was NOT archived")
    auth, exc = _authenticate(request, args, db)
    if exc is not None:
        return _error(mid, -32001, f"Authentication failed: {exc.detail}")
    card_id = args.get("session_id")
    if card_id:
        from app.models import ArchiveSession
        sess = db.get(ArchiveSession, card_id)
        if sess is None or sess.tenant_id != auth.tenant_id:
            return _error(mid, -32002,
                "Archive session not found for this API key; turn was NOT archived. "
                "Open a session first via POST /v1/archive/session with the same key.")
        if sess.closed_at is not None:
            return _error(mid, -32002,
                "Archive session is closed; turn was NOT archived. "
                "Open a new session via POST /v1/archive/session.")
    session_token = args.get("session_token") or ("mcp-" + secrets.token_hex(12))
    if len(session_token) < 16:
        session_token = (session_token + "-" + secrets.token_hex(8))[:64]
    payload = MemoryStore(
        user_token=DEFAULT_USER_TOKEN,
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
    return _text_result(mid, body)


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
        args = params.get("arguments") or {}
        name = params.get("name")
        if name == "archive_turn":
            return _call_archive_turn(mid, args, request, db)
        if name == "store_memory":
            return _call_store(mid, args, request, db)
        if name == "recall_memory":
            return _call_recall(mid, args, request, db)
        return _error(mid, -32602, "Unknown tool")
    return _error(mid, -32601, "Method not found")
