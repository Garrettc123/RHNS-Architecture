"""ASGI middleware that caps request body size before any route parses it."""
from __future__ import annotations

import json

DEFAULT_MAX_BODY_BYTES = 64 * 1024


class BodySizeLimitMiddleware:
    """Reject bodies above ``max_bytes`` with 413 before the app sees them.

    The body is buffered up to ``max_bytes`` (rejected early from
    Content-Length when declared), then replayed to the app. An oversized
    request, authenticated or not, therefore costs at most ``max_bytes`` of
    buffering and is never parsed.
    """

    def __init__(self, app, max_bytes: int = DEFAULT_MAX_BODY_BYTES):
        if type(max_bytes) is not int or max_bytes < 1:
            raise ValueError("max_bytes must be a positive integer")
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, send) -> None:
        body = json.dumps(
            {"detail": f"Request body exceeds the {self.max_bytes}-byte limit."}
        ).encode()
        await send({
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())],
        })
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = -1
                if declared < 0 or declared > self.max_bytes:
                    return await self._reject(send)

        chunks = []
        total = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body = message.get("body", b"")
            total += len(body)
            if total > self.max_bytes:
                return await self._reject(send)
            chunks.append(body)
            if not message.get("more_body", False):
                break

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


async def read_bounded_json(request, max_bytes: int = DEFAULT_MAX_BODY_BYTES):
    """Read a JSON body after authentication: 415 wrong type, 413 too large, 400 invalid."""
    from fastapi import HTTPException

    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != "application/json":
        raise HTTPException(status_code=415, detail="Content-Type must be application/json.")
    declared = request.headers.get("content-length")
    if declared:
        try:
            too_large = int(declared) > max_bytes
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header.") from None
        if too_large:
            raise HTTPException(status_code=413, detail=f"Request body exceeds the {max_bytes}-byte limit.")
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail=f"Request body exceeds the {max_bytes}-byte limit.")
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=400, detail="Request body must be valid JSON.") from None
    except RecursionError:
        raise HTTPException(status_code=400, detail="Request body nests too deeply.") from None
