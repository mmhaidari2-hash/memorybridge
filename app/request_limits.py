import json

from app.config import get_settings

# Archive photo uploads carry base64 phone photos; the default 256KB
# body limit rejects real photos. A 10MB photo is ~13.3MB as base64
# JSON, so the body limit must cover the encoding, not just the photo:
# the handler enforces the 10MB decoded limit with a clean 413.
PHOTO_MAX_BYTES = 10 * 1024 * 1024
PHOTO_UPLOAD_MAX_BYTES = (PHOTO_MAX_BYTES * 4 // 3) + 64 * 1024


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
    are replayed to the app unchanged.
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
                    await self._reject(send, 400, "Invalid Content-Length")
                    return
                if length > max_bytes:
                    await self._reject(send, 413, "Request body too large")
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
                await self._reject(send, 413, "Request body too large")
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

    @staticmethod
    async def _reject(send, status, detail):
        payload = json.dumps({"detail": detail}).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})
