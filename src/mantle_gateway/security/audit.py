"""JSON-lines audit log, written off the request path.

Events are queued and a single writer thread serialises them to stdout, so a slow log pipe never
delays a request. If the queue fills up, events are dropped and counted rather than blocking.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from .context import RequestContext

_STOP = object()


def _stdout(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


class AuditLog:
    def __init__(self, write: Callable[[str], None] | None = None, max_queue: int = 10_000, on_drop=None):
        self.write = write or _stdout
        self._queue: queue.Queue = queue.Queue(maxsize=max_queue)
        self._on_drop = on_drop
        self.dropped = 0
        self._thread = threading.Thread(target=self._run, name="audit-log", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                self.write(json.dumps(item, separators=(",", ":"), ensure_ascii=False, default=str))
            except Exception:  # noqa: BLE001 - never let a bad event or closed pipe kill the writer
                self.dropped += 1
            finally:
                self._queue.task_done()

    def emit(self, event: dict) -> None:
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            self.dropped += 1
            if self._on_drop:
                self._on_drop()

    def flush(self) -> None:
        self._queue.join()

    def close(self) -> None:
        self._queue.put(_STOP)
        self._thread.join(timeout=5)


def build_event(ctx: RequestContext, duration: float, include_content: bool) -> dict:
    if ctx.event:
        name = ctx.event
    elif ctx.findings:
        name = "inspection_flagged"
    else:
        name = "request_completed"
    event: dict = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "event": name,
        "request_id": ctx.request_id,
        "principal": ctx.principal.id if ctx.principal else None,
        "client_ip": ctx.client_ip,
        "method": ctx.method,
        "path": ctx.path,
        "endpoint": ctx.endpoint,
        "model": ctx.model,
        "upstream_model": ctx.upstream_model,
        "stream": ctx.stream,
        "status": ctx.status,
        "duration_ms": round(duration * 1000),
        "bytes_in": ctx.bytes_in,
        "bytes_out": ctx.bytes_out,
        "input_tokens": ctx.input_tokens,
        "output_tokens": ctx.output_tokens,
    }
    if ctx.cost_micros is not None:
        event["cost"] = ctx.cost_micros / 1_000_000
    if ctx.end_user:
        event["end_user"] = ctx.end_user
    if ctx.detail:
        event["detail"] = ctx.detail
    if ctx.error:
        event["error"] = ctx.error
    if ctx.findings:
        event["findings"] = [f.as_dict() for f in ctx.findings]
    if include_content:
        content = {}
        if ctx.request_text is not None:
            content["request"] = ctx.request_text
        if ctx.response_text is not None:
            content["response"] = ctx.response_text
        if content:
            event["content"] = content
    return event
