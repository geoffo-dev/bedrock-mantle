"""Pure-ASGI middleware (so streams are never buffered): request IDs, body-size limit, completion hook."""

from __future__ import annotations

import json
import re
import uuid

from fastapi import HTTPException

from .context import RequestContext, request_id_var

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}")


class SecurityMiddleware:
    def __init__(self, app, security, max_body_bytes: int = 0) -> None:
        self.app = app
        self.security = security
        self.max_body = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k: v for k, v in scope.get("headers") or []}
        supplied = headers.get(b"x-request-id", b"").decode("latin-1")
        request_id = supplied if _REQUEST_ID_RE.fullmatch(supplied) else uuid.uuid4().hex
        client = scope.get("client")
        ctx = RequestContext(
            request_id=request_id,
            method=scope.get("method", ""),
            path=scope.get("path", ""),
            client_ip=client[0] if client else None,
        )
        scope.setdefault("state", {})["ctx"] = ctx
        token = request_id_var.set(request_id)
        limit = self.max_body
        started = False

        async def send_wrapped(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                ctx.status = message["status"]
                message = {
                    **message,
                    "headers": [*message.get("headers", []), (b"x-request-id", request_id.encode())],
                }
            elif message["type"] == "http.response.body":
                ctx.bytes_out += len(message.get("body") or b"")
            await send(message)

        async def receive_wrapped():
            message = await receive()
            if message["type"] == "http.request":
                ctx.bytes_in += len(message.get("body") or b"")
                if limit and ctx.bytes_in > limit:
                    raise HTTPException(status_code=413, detail=f"Request body exceeds {limit} bytes")
            return message

        metrics = self.security.metrics
        if metrics:
            metrics.in_flight.inc()
        try:
            declared = headers.get(b"content-length", b"")
            if limit and declared.isdigit() and int(declared) > limit:
                body = json.dumps(
                    {
                        "error": {
                            "message": f"Request body exceeds {limit} bytes",
                            "type": "invalid_request_error",
                            "param": None,
                            "code": None,
                        }
                    }
                ).encode()
                await send_wrapped(
                    {
                        "type": "http.response.start",
                        "status": 413,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send_wrapped({"type": "http.response.body", "body": body})
                return
            await self.app(scope, receive_wrapped, send_wrapped)
        except BaseException:
            if not started:
                ctx.status = 500
            raise
        finally:
            if metrics:
                metrics.in_flight.dec()
            request_id_var.reset(token)
            self.security.complete(ctx)


class ApiCors:
    """CORS for /v1 only, so a browser app on an allowed origin can call the API with a key.

    /admin and /portal are never given CORS headers: they are same-origin apps using cookies.
    Credentials (cookies) are not allowed cross-origin; API keys travel in a header.
    """

    def __init__(self, app, origins: list[str]) -> None:
        from starlette.middleware.cors import CORSMiddleware

        self.app = app
        self.cors = CORSMiddleware(
            app,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["x-request-id", "retry-after"],
            max_age=600,
        )

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/v1"):
            await self.cors(scope, receive, send)
        else:
            await self.app(scope, receive, send)
