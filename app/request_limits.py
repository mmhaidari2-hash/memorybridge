from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.config import get_settings

# Archive photo uploads carry base64 phone photos; the default 256KB
# body limit rejects real photos. Allow up to 10MB on that route only.
PHOTO_UPLOAD_MAX_BYTES = 10 * 1024 * 1024


def _limit_for(request: Request) -> int:
    path = request.url.path
    if request.method == "POST" and path.startswith("/v1/archive/") \
            and path.endswith("/photo"):
        return max(get_settings().max_request_bytes, PHOTO_UPLOAD_MAX_BYTES)
    return get_settings().max_request_bytes


class RequestSizeLimitMiddleware(BaseHTTPMiddleware):
    """Reject oversized bodies early using Content-Length when present."""

    async def dispatch(self, request: Request, call_next) -> Response:
        max_bytes = _limit_for(request)
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                length = int(content_length)
            except ValueError:
                return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length"})
            if length > max_bytes:
                return JSONResponse(status_code=413, content={"detail": "Request body too large"})

        return await call_next(request)
