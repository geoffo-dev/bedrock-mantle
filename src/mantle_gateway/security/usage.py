"""Meter (and optionally capture the text of) an SSE stream that is relayed without translation."""

from __future__ import annotations

import json

from .context import RequestContext
from .inspect.text import stream_text, stream_usage


class StreamTap:
    """Feed it the relayed bytes. By default it parses only the few events that mention usage."""

    def __init__(self, ctx: RequestContext, capture_text: bool = False, max_chars: int = 200_000) -> None:
        self.ctx = ctx
        self.capture_text = capture_text
        self.max_chars = max_chars
        self._buf = b""
        self._parts: list[str] = []
        self._chars = 0

    def feed(self, chunk: bytes) -> None:
        data = self._buf + chunk
        lines = data.split(b"\n")
        self._buf = lines.pop()
        if len(self._buf) > 1_000_000:  # not line-delimited; stop buffering
            self._buf = b""
        for line in lines:
            if not line.startswith(b"data:") or not (self.capture_text or b'"usage"' in line):
                continue
            try:
                obj = json.loads(line[5:])
            except ValueError:
                continue
            self.feed_obj(obj)

    def feed_obj(self, obj) -> None:
        self.ctx.merge_usage(stream_usage(obj))
        if self.capture_text and self._chars < self.max_chars:
            text = stream_text(obj)
            if text:
                self._parts.append(text)
                self._chars += len(text)

    @property
    def text(self) -> str:
        return "".join(self._parts)[: self.max_chars]
