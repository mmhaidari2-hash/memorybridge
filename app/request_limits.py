import json

from app.config import get_settings

# Archive photo uploads carry base64 phone photos; the default 256KB
# body limit rejects real photos. A 10MB photo is ~13.3MB as base64
# JSON, so the body limit must cover the encoding, not just the photo:
# the handler enforces the 10MB decoded limit with a clean 413.
PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_UPLOAD_MAX_BYTES = (PHOTO_MAX_BYTES * 4 // 3) + 64 * 1024

# When a body is rejected, the rest of it must be drained (read and
# discarded) before returning. Answering 413 while the client is still
# uploading leaves unread bytes in the socket; the server/proxy then
# resets the connection and the client sees EOF/reset instead of the
# 413 (proved live 1 Jan 2027: >10MB photo and even a 2MB turn body
# died with EOF, while in-process TestClient showed a clean 413).
# Draining is capped so a hostile endless upload cannot pin the
# connection forever; past the cap the connection is simply closed.
DRAIN_MAX_BYTES = 64 * 1024 * 1024


def _limit_for(scope) -> int:
    path = scope.get("path", "")
    if scope.get("method") == "POST" and path.startswith("/v1/archive/") \
            and path.endswith("/photo"):
        return max(get_settings().max_request_bytes, PHOTO_UPLOAD_MAX_BYTES)
    return get_settings().max_request_bytes


class RequestSizeLimitMiddleware:
    """Pure-ASGI body-size limit.

    Counts actual bytes received (Content-Length can lie or be absent
    on chunked uploads) and answers a clean JSON 413 instead of
    letting the connection die mid-upload. Bodies within the limit
    are replayed to the app unchanged. Rejected bodies are drained
    (up to DRAIN_MAX_BYTES) so the client actually receives the 413
    over a real socket instead of a connection reset.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        max_bytes = _limit_for(scope)
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    length = int(value)
                except ValueError:
                    await self._reject(send, receive, 400,
                                       "Invalid Content-Length")
                    return
                if length > max_bytes:
                    await self._reject(send, receive, 413,
                                       "Request body too large")
                    return
                break

        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            body += message.get("body", b"")
            if len(body) > max_bytes:
                await self._reject(send, receive, 413,
                                   "Request body too large",
                                   already_read=len(body),
                                   more_body=bool(message.get("more_body")))
                return
            if not message.get("more_body"):
                break

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    @classmethod
    async def _reject(cls, send, receive, status, detail,
                      already_read=0, more_body=True):
        # Drain whatever the client is still uploading BEFORE
        # answering: replying first still lets uvicorn/proxies reset
        # the socket with unread body in flight (proved over real
        # HTTP 1 Jan 2027), so the client never sees the 413.
        drained = already_read
        while more_body and drained <= DRAIN_MAX_BYTES:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            drained += len(message.get("body", b""))
            more_body = bool(message.get("more_body"))
        payload = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": payload})
