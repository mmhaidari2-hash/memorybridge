"""Oversize bodies must get a clean 413 over a REAL socket.

Regression (live, 1 Jan 2027): the middleware answered 413 without
reading the rest of the upload; the socket was reset with unread body
in flight and clients saw EOF/reset instead of the 413 (>10MB photo,
even a 2MB turn body through the live proxy). In-process TestClient
buffers the whole body, so it showed a clean 413 and hid the flaw.
These tests therefore run uvicorn on a real port and post with
urllib, exactly like the failing live client.
"""
import base64
import json
import threading
import urllib.error
import urllib.request

import uvicorn

from app.request_limits import RequestSizeLimitMiddleware


async def _echo(scope, receive, send):
    body = b""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    payload = json.dumps({"ok": True, "bytes": len(body)}).encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(payload)).encode())]})
    await send({"type": "http.response.body", "body": payload})


class _Server:
    def __enter__(self):
        config = uvicorn.Config(RequestSizeLimitMiddleware(_echo),
                                host="127.0.0.1", port=0, log_level="error")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        while not self.server.started:
            pass
        self.port = self.server.servers[0].sockets[0].getsockname()[1]
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def post(self, path, data):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()


def _photo_body(mb):
    raw = b"\xff\xd8\xff\xe0" + b"\x00" * int(mb * 1024 * 1024)
    return json.dumps(
        {"data_b64": base64.b64encode(raw).decode()}).encode()


def test_oversize_photo_clean_413_real_socket():
    with _Server() as server:
        status, _ = server.post("/v1/archive/x/photo", _photo_body(9.9))
        assert status == 200
        for mb in (10.2, 12):
            status, body = server.post("/v1/archive/x/photo",
                                       _photo_body(mb))
            assert status == 413, (mb, status, body[:100])
            assert b"too large" in body


def test_oversize_turn_clean_413_real_socket():
    with _Server() as server:
        data = json.dumps({"text": "x" * 2_000_000}).encode()
        status, body = server.post("/v1/archive/x/turn", data)
        assert status == 413
        assert b"too large" in body


def test_chunked_oversize_clean_413_real_socket():
    # No Content-Length: the middleware discovers the size mid-stream
    # and must still drain the remainder before answering.
    with _Server() as server:
        def chunks():
            yield b'{"text": "'
            for _ in range(40):
                yield b"x" * 100_000
            yield b'"}'
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/v1/archive/x/turn",
            data=chunks(), method="POST",
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as e:
            status, body = e.code, e.read()
        assert status == 413
        assert b"too large" in body
