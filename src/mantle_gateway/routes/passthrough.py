"""Native passthroughs: Anthropic Messages (/v1/messages) and OpenAI Responses (/v1/responses).

These let tools such as Claude Code (ANTHROPIC_BASE_URL) or Codex CLI use the same gateway and key.
Bodies are forwarded as-is apart from model-alias resolution; responses are relayed verbatim. The model
allow-list, per-key policy, limits and content inspection apply exactly as on /v1/chat/completions.
"""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse

from ..auth import require
from ..upstream import Upstream
from .common import STREAM_HEADERS, authorize_model, guard, read_json, relay_bytes, screen_request, state

log = logging.getLogger(__name__)
router = APIRouter()

_RELAYED_RESPONSE_HEADERS = ("request-id", "x-amzn-requestid", "anthropic-ratelimit-requests-remaining")


async def _proxy(
    request: Request, upstream: Upstream, url: str, body: dict, headers: dict, params, stream: bool
) -> Response:
    security, ctx = guard(request)
    ctx.stream = stream
    resp = await upstream.send("POST", url, json_body=body, headers=headers, params=params, stream=stream)
    out_headers = {k: resp.headers[k] for k in _RELAYED_RESPONSE_HEADERS if k in resp.headers}
    media_type = resp.headers.get("content-type", "text/event-stream" if stream else "application/json")
    if stream and resp.status_code < 400:
        return StreamingResponse(
            relay_bytes(resp, request),
            status_code=resp.status_code,
            media_type=media_type,
            headers={**STREAM_HEADERS, **out_headers},
        )
    content = await resp.aread() if stream else resp.content
    if stream:
        await resp.aclose()
    if resp.status_code < 400 and (security.metering or security.want_output_text):
        try:
            data = json.loads(content)
        except ValueError:
            data = None
        if data is not None:
            data = await security.finish_json(ctx, data)
            if security.settings.inspect_output and security.inspecting:  # may have been redacted
                content = json.dumps(data, ensure_ascii=False).encode()
    return Response(content=content, status_code=resp.status_code, media_type=media_type, headers=out_headers)


@router.post("/v1/messages", dependencies=[Depends(require("messages"))])
@router.post("/v1/messages/count_tokens", dependencies=[Depends(require("messages"))])
async def anthropic_messages(request: Request):
    settings, _, upstream = state(request)
    body = await read_json(request)
    body["model"] = authorize_model(request, body.get("model")).upstream_id
    await screen_request(request, body, "messages")
    suffix = request.url.path.removeprefix("/v1/messages")
    if suffix:
        body.pop("max_tokens", None)  # count_tokens takes no max_tokens (a per-key cap may have added one)
    url = upstream.mantle(f"/anthropic/v1/messages{suffix}")
    headers = {"anthropic-version": request.headers.get("anthropic-version") or settings.anthropic_version}
    if request.headers.get("anthropic-beta"):
        headers["anthropic-beta"] = request.headers["anthropic-beta"]
    stream = bool(body.get("stream"))
    log.info("passthrough anthropic path=%s model=%s stream=%s", suffix or "/", body.get("model"), stream)
    params = list(request.query_params.multi_items())
    return await _proxy(request, upstream, url, body, headers, params, stream)


@router.post("/v1/responses", dependencies=[Depends(require("responses"))])
async def openai_responses(request: Request):
    _, _, upstream = state(request)
    body = await read_json(request)
    model = authorize_model(request, body.get("model"))
    body["model"] = model.upstream_id
    await screen_request(request, body, "responses")
    url = upstream.mantle(f"/{model.base}/responses")
    stream = bool(body.get("stream"))
    log.info("passthrough responses base=%s model=%s stream=%s", model.base, body.get("model"), stream)
    return await _proxy(request, upstream, url, body, {}, list(request.query_params.multi_items()), stream)
