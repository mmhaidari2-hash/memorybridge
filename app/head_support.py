"""HEAD support for GET routes (monitors, health checks, crawlers).

Starlette routes registered for GET do not reliably answer HEAD
through this app's BaseHTTPMiddleware stack — monitors probing
``HEAD /health`` got 405. This pure-ASGI middleware rewrites a HEAD
request to GET, runs the normal handler chain, and strips the body:
the response keeps the GET status and headers (security headers
included — this middleware is registered innermost, so
SecurityHeadersMiddleware still wraps it) with an empty body.

Semantics fall out of the rewrite: a HEAD on a POST-only route
rewrites to GET on that route and stays 405; a HEAD on an unknown
path stays 404. Content-Length keeps the GET value when the handler
set one, and is otherwise set to the measured GET body length (the
outer BaseHTTPMiddleware layers may still normalize it — monitors
only need status + headers).
"""

from __future__ import annotations

import os


class HeadMiddleware:
    """Run GET handlers for HEAD requests and strip the body."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") != "HEAD":
            await self.app(scope, receive, send)
            return

        get_scope = dict(scope)
        get_scope["method"] = "GET"

        start_message = None
        body_length = 0

        async def send_wrapper(message):
            nonlocal start_message, body_length
            message_type = message["type"]
            if message_type == "http.response.start":
                # Deferred until the body is measured so a missing
                # Content-Length can be filled with the GET length.
                start_message = message
                return
            if message_type == "http.response.body":
                body_length += len(message.get("body", b""))
                if message.get("more_body", False):
                    return
                await send(_start_with_length(start_message, body_length))
                await send({"type": "http.response.body", "body": b""})
                return
            if message_type == "http.response.pathsend":
                # FileResponse zero-copy path: measure the file, send
                # no bytes.
                try:
                    body_length = os.path.getsize(message["path"])
                except OSError:
                    body_length = 0
                await send(_start_with_length(start_message, body_length))
                await send({"type": "http.response.body", "body": b""})
                return
            await send(message)

        await self.app(get_scope, receive, send_wrapper)


def _start_with_length(start_message, body_length: int):
    """The deferred response-start, Content-Length ensured.

    An existing Content-Length already describes the GET body and is
    kept verbatim; a missing one is set to the measured GET body
    length. Status and every other header pass through untouched.
    """
    if start_message is None:
        return {
            "type": "http.response.start",
            "status": 500,
            "headers": [[b"content-length", b"0"]],
        }
    headers = [list(pair) for pair in start_message.get("headers", [])]
    if not any(name.lower() == b"content-length" for name, _value in headers):
        headers.append([b"content-length", str(body_length).encode("ascii")])
    adjusted = dict(start_message)
    adjusted["headers"] = headers
    return adjusted
