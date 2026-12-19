"""POST /v1/chat/completions: route each model to the right Mantle API surface."""

from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from ..auth import require
from ..catalog import NUMBERED_GPT_RE, ResolvedModel
from ..config import Settings
from ..sse import iter_bedrock_events
from ..translate.chat_to_messages import (
    MessagesStreamTranslator,
    build_messages_request,
    messages_response_to_chat,
    remote_image_urls,
)
from ..translate.chat_to_responses import (
    ResponsesStreamTranslator,
    build_responses_request,
    responses_to_chat,
)
from ..upstream import Upstream, error_from_body
from .common import (
    STREAM_HEADERS,
    authorize_model,
    guard,
    inline_remote_images,
    read_json,
    relay_bytes,
    screen_request,
    state,
    translate_stream,
)

log = logging.getLogger(__name__)
router = APIRouter(dependencies=[Depends(require("chat"))])

BEDROCK_ANTHROPIC_VERSION = "bedrock-2023-05-31"
EVENTSTREAM = "application/vnd.amazon.eventstream"


@router.post("/v1/chat/completions")
async def chat_completions(request: Request):
    settings, _, upstream = state(request)
    body = await read_json(request)
    name = body.get("model")
    model = authorize_model(request, name)
    if model.type == "embedding":
        raise HTTPException(status_code=400, detail=f"{name!r} is an embedding model; use /v1/embeddings")
    stream = request.state.ctx.stream = bool(body.get("stream"))
    await screen_request(request, body, "chat")
    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    log.info(
        "chat model=%s upstream=%s api=%s base=%s stream=%s",
        name,
        model.upstream_id,
        model.api,
        model.base,
        stream,
    )
    if model.api in ("messages", "bedrock"):
        return await _via_messages(request, body, model, settings, upstream, stream, include_usage)
    if model.api == "responses":
        return await _via_responses(request, body, model, settings, upstream, stream, include_usage)
    return await _via_chat(request, body, model, upstream, stream)


async def _json(request: Request, data) -> JSONResponse:
    security, ctx = guard(request)
    return JSONResponse(await security.finish_json(ctx, data))


async def _via_messages(
    request: Request,
    body: dict,
    model: ResolvedModel,
    settings: Settings,
    upstream: Upstream,
    stream: bool,
    include_usage: bool,
):
    req = build_messages_request(body, model, settings, stream)

    def set_source(block: dict, media_type: str, data: str) -> None:
        block["source"] = {"type": "base64", "media_type": media_type, "data": data}

    await inline_remote_images(remote_image_urls(req), upstream.client, settings, set_source)
    if model.api == "bedrock":
        # bedrock-runtime InvokeModel takes the same Messages body, with the model in the URL and the
        # version in the body. It reaches models (and eu./global. inference profiles) that Mantle's own
        # catalogue lacks in a region.
        req.pop("model")
        req.pop("stream", None)
        req["anthropic_version"] = BEDROCK_ANTHROPIC_VERSION
        url = upstream.runtime(f"/model/{quote(model.upstream_id, safe='')}/invoke")
        stream_url, headers, stream_headers = url + "-with-response-stream", {}, {"accept": EVENTSTREAM}
    else:
        url = stream_url = upstream.mantle("/anthropic/v1/messages")
        headers = stream_headers = {"anthropic-version": settings.anthropic_version}
    if not stream:
        data = await upstream.request_json("POST", url, json_body=req, headers=headers)
        return await _json(request, messages_response_to_chat(data, model.public_id, settings))
    resp = await upstream.open_stream("POST", stream_url, json_body=req, headers=stream_headers)
    events = iter_bedrock_events(resp.aiter_bytes()) if model.api == "bedrock" else None
    translator = MessagesStreamTranslator(model.public_id, settings, include_usage)
    return StreamingResponse(
        translate_stream(resp, translator, events, request),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )


async def _via_responses(
    request: Request,
    body: dict,
    model: ResolvedModel,
    settings: Settings,
    upstream: Upstream,
    stream: bool,
    include_usage: bool,
):
    req = build_responses_request(body, model, settings, stream)
    url = upstream.mantle(f"/{model.base}/responses")
    if not stream:
        data = await upstream.request_json("POST", url, json_body=req)
        return await _json(request, responses_to_chat(data, model.public_id, settings))
    resp = await upstream.open_stream("POST", url, json_body=req)
    translator = ResponsesStreamTranslator(model.public_id, settings, include_usage)
    return StreamingResponse(
        translate_stream(resp, translator, None, request),
        media_type="text/event-stream",
        headers=STREAM_HEADERS,
    )


async def _via_chat(request: Request, body: dict, model: ResolvedModel, upstream: Upstream, stream: bool):
    security, _ = guard(request)
    payload = {**body, "model": model.upstream_id}
    if not model.allow_sampling:
        for key in ("temperature", "top_p", "top_k", "frequency_penalty", "presence_penalty"):
            payload.pop(key, None)
    if model.max_tokens and not (payload.get("max_tokens") or payload.get("max_completion_tokens")):
        payload["max_tokens"] = model.max_tokens
    if NUMBERED_GPT_RE.search(model.upstream_id) and "max_tokens" in payload:
        payload.setdefault("max_completion_tokens", payload.pop("max_tokens"))
    if model.default_effort and "reasoning_effort" not in payload:
        payload["reasoning_effort"] = model.default_effort
    url = upstream.mantle(f"/{model.base}/chat/completions")
    if not stream:
        resp = await upstream.send("POST", url, json_body=payload)
        if resp.status_code >= 400:
            raise error_from_body(resp.status_code, resp.content)
        data = resp.json()
        if isinstance(data, dict):
            data["model"] = model.public_id
        return await _json(request, data)
    if security.metering:
        # Usage only appears in a chat stream when asked for; the client then also sees the usage chunk.
        options = payload.get("stream_options")
        payload["stream_options"] = {**(options if isinstance(options, dict) else {}), "include_usage": True}
    resp = await upstream.open_stream("POST", url, json_body=payload)
    return StreamingResponse(
        relay_bytes(resp, request), media_type="text/event-stream", headers=STREAM_HEADERS
    )
