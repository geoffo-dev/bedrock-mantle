"""Helpers shared by the route modules."""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException, Request

from ..catalog import Catalog, ResolvedModel
from ..config import Settings
from ..security.context import RequestContext
from ..security.core import Security
from ..security.usage import StreamTap
from ..sse import DONE, iter_sse, sse_data
from ..translate.common import TranslationError
from ..upstream import Upstream

log = logging.getLogger(__name__)

STREAM_HEADERS = {"cache-control": "no-cache", "x-accel-buffering": "no"}


def state(request: Request) -> tuple[Settings, Catalog, Upstream]:
    app_state = request.app.state
    return app_state.settings, app_state.catalog, app_state.upstream


async def read_json(request: Request) -> dict:
    try:
        body = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return body


def guard(request: Request) -> tuple[Security, RequestContext]:
    return request.app.state.security, request.state.ctx


def authorize_model(request: Request, name: object) -> ResolvedModel:
    """Resolve the requested model, enforcing the gateway catalog and the caller's model policy."""
    security, ctx = guard(request)
    catalog: Catalog = request.app.state.catalog
    if not isinstance(name, str) or not name:
        raise HTTPException(status_code=400, detail="'model' is required")
    if not catalog.is_allowed(name):
        raise HTTPException(status_code=404, detail=f"Model {name!r} is not enabled on this gateway")
    model = catalog.resolve(name)
    ctx.model, ctx.upstream_model, ctx.model_known = model.public_id, model.upstream_id, model.configured
    ctx.price = model.price
    security.check_model(ctx, name, model.public_id, model.upstream_id)
    return model


async def screen_request(request: Request, body: dict, kind: str) -> None:
    """Content inspection (may block or redact in place), then the caller's output-token cap."""
    security, ctx = guard(request)
    await security.inspect_request(ctx, body, kind)
    if kind != "embeddings":
        security.cap_tokens(ctx, body, kind)


async def translate_stream(
    resp: httpx.Response,
    translator,
    events: AsyncIterator[tuple[str | None, str]] | None = None,
    request: Request | None = None,
) -> AsyncIterator[bytes]:
    """Re-emit an upstream stream (SSE unless `events` is given) as OpenAI chat.completion.chunk events."""
    security, ctx = guard(request) if request else (None, None)
    tap = StreamTap(ctx, capture_text=True) if security and security.want_output_text else None
    try:
        async for event, data in events or iter_sse(resp.aiter_lines()):
            if data.strip() == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            for chunk in translator.feed(event, obj):
                if tap:
                    tap.feed_obj(chunk)
                yield sse_data(chunk)
            if translator.done:
                break
        for chunk in translator.finish():
            yield sse_data(chunk)
    except httpx.HTTPError as exc:
        log.warning("Upstream stream interrupted: %s", exc)
        yield sse_data(
            {"error": {"message": f"Upstream stream interrupted: {exc}", "type": "upstream_error"}}
        )
    finally:
        await resp.aclose()
        if ctx:
            ctx.merge_usage(getattr(translator, "usage", None))
    yield DONE
    if tap:
        await security.finish_stream(ctx, tap.text)


async def relay_bytes(resp: httpx.Response, request: Request | None = None) -> AsyncIterator[bytes]:
    """Relay an upstream body untouched, metering it (and capturing its text) only when something needs it."""
    security, ctx = guard(request) if request else (None, None)
    tap = None
    if security and (security.metering or security.want_output_text):
        tap = StreamTap(ctx, capture_text=security.want_output_text)
    try:
        async for chunk in resp.aiter_bytes():
            if tap:
                tap.feed(chunk)
            yield chunk
    finally:
        await resp.aclose()
    if tap and tap.capture_text:
        await security.finish_stream(ctx, tap.text)


def _is_public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        addr = ipaddress.ip_address(info[4][0])
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast:
            return False
    return True


async def inline_remote_images(
    blocks: list[dict],
    client: httpx.AsyncClient,
    settings: Settings,
    set_source: Callable[[dict, str, str], None],
) -> None:
    """Download http(s) images and inline them as base64 (only when FETCH_REMOTE_IMAGES is on).

    Private, loopback and link-local addresses are refused so clients can't reach internal endpoints.
    """
    if not blocks or not settings.fetch_remote_images:
        return
    for block in blocks:
        url = block["source"]["url"]
        host = urlparse(url).hostname or ""
        if not await asyncio.to_thread(_is_public_host, host):
            raise TranslationError(f"Refusing to fetch image from non-public host {host!r}")
        content = bytearray()
        try:
            async with client.stream("GET", url, follow_redirects=False, timeout=30) as r:
                if r.status_code >= 400:
                    raise TranslationError(f"Could not fetch image {url}: HTTP {r.status_code}")
                async for chunk in r.aiter_bytes():  # stop reading as soon as the cap is passed
                    content += chunk
                    if len(content) > settings.max_image_bytes:
                        raise TranslationError(f"Image {url} exceeds {settings.max_image_bytes} bytes")
                media_type = (r.headers.get("content-type") or "image/png").split(";")[0].strip()
        except httpx.HTTPError as exc:
            raise TranslationError(f"Could not fetch image {url}: {exc}") from exc
        set_source(block, media_type, base64.b64encode(bytes(content)).decode())
