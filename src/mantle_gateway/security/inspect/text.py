"""Find the natural-language strings in request and response bodies, so they can be scanned or redacted.

A `Ref` is (container, key): reading `container[key]` gives the text and assigning to it rewrites the
body in place. Binary payloads (images, documents), tool-call arguments and IDs are left alone.
"""

from __future__ import annotations

from typing import Any

Ref = tuple[Any, Any]
_TEXT_KEYS = ("text", "content", "output")


def _walk(node: Any, refs: list[Ref]) -> None:
    if isinstance(node, list):
        for i, item in enumerate(node):
            if isinstance(item, str):
                refs.append((node, i))
            else:
                _walk(item, refs)
    elif isinstance(node, dict):
        for key in _TEXT_KEYS:
            value = node.get(key)
            if isinstance(value, str):
                refs.append((node, key))
            elif isinstance(value, list | dict):
                _walk(value, refs)


def _last_turn(items: list) -> list:
    """The items after the last assistant output: the new user turn and any tool results."""
    start = 0
    for i, item in enumerate(items):
        if isinstance(item, dict) and (
            item.get("role") == "assistant" or item.get("type") in ("function_call", "reasoning")
        ):
            start = i + 1
    return items[start:]


def request_refs(body: dict, kind: str, scope: str = "last_user") -> list[Ref]:
    """kind: chat | messages | responses | embeddings.  scope: last_user | all."""
    refs: list[Ref] = []
    everything = scope == "all"
    if kind == "embeddings":
        if isinstance(body.get("input"), str):
            refs.append((body, "input"))
        else:
            _walk(body.get("input"), refs)
        return refs
    if kind == "responses":
        if everything and isinstance(body.get("instructions"), str):
            refs.append((body, "instructions"))
        items = body.get("input")
        if isinstance(items, str):
            refs.append((body, "input"))
        elif isinstance(items, list):
            _walk(items if everything else _last_turn(items), refs)
        return refs
    if everything and kind == "messages":
        if isinstance(body.get("system"), str):
            refs.append((body, "system"))
        else:
            _walk(body.get("system"), refs)
    messages = body.get("messages")
    if isinstance(messages, list):
        _walk(messages if everything else _last_turn(messages), refs)
    return refs


def response_refs(data: Any) -> list[Ref]:
    """Text in a non-streaming chat completion, Anthropic message or Responses object."""
    refs: list[Ref] = []
    if not isinstance(data, dict):
        return refs
    for choice in data.get("choices") or []:
        if isinstance(choice, dict):
            _walk(choice.get("message"), refs)
    _walk(data.get("content"), refs)
    _walk(data.get("output"), refs)
    return refs


def texts(refs: list[Ref]) -> list[str]:
    return [container[key] for container, key in refs if container[key]]


def stream_text(obj: Any) -> str:
    """The text delta carried by one streaming event (OpenAI chat, Anthropic Messages or Responses)."""
    if not isinstance(obj, dict):
        return ""
    choices = obj.get("choices")
    if isinstance(choices, list):
        parts = [(c.get("delta") or {}).get("content") for c in choices if isinstance(c, dict)]
        return "".join(p for p in parts if isinstance(p, str))
    delta = obj.get("delta")
    if isinstance(delta, dict):
        return delta.get("text") if isinstance(delta.get("text"), str) else ""
    if isinstance(delta, str) and obj.get("type") == "response.output_text.delta":
        return delta
    return ""


def stream_usage(obj: Any) -> dict | None:
    if not isinstance(obj, dict):
        return None
    for holder in (obj, obj.get("message"), obj.get("response")):
        if isinstance(holder, dict) and isinstance(holder.get("usage"), dict):
            return holder["usage"]
    return None
