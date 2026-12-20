"""Usage history for the admin UI: hourly rollups per key / model / end user, and recent events.

Requests only touch process memory; a background task flushes the totals every few seconds, so the
load on Redis does not grow with traffic. Rollups and event rows never hold prompt or response text.
Text recorded for chosen callers (the `record` control) is stored apart from them, keyed by request
ID, and expires on its own.
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta

log = logging.getLogger(__name__)

SEP = "\t"
SECURITY_EVENTS = (
    "auth_failure",
    "policy_denied",
    "rate_limited",
    "inspection_blocked",
    "inspection_flagged",
)
METRICS = ("requests", "input_tokens", "output_tokens", "cost_micros", "errors", *SECURITY_EVENTS)
_PER_USER_MODEL = ("requests", "input_tokens", "output_tokens", "cost_micros")
_FAMILIES = {"model": "u", "user": "uu", "user_model": "um"}  # rollup kind -> Redis key family
_PENDING_CONTENT_MAX = 2000
_MEMORY_CONTENT_MAX = 2000
_HOUR_FMT = "%Y%m%d%H"
_PENDING_EVENTS_MAX = 5000


def hour_key(when: datetime) -> str:
    return when.astimezone(UTC).strftime(_HOUR_FMT)


def hours_between(start: datetime, end: datetime) -> list[str]:
    cursor = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out = []
    while cursor <= end:
        out.append(cursor.strftime(_HOUR_FMT))
        cursor += timedelta(hours=1)
    return out


def _label(value: object) -> str:
    """A client-supplied value made safe to use inside a rollup field name."""
    return "".join(c if c.isprintable() else " " for c in str(value))[:200].strip() or "-"


def _increments(event: dict, known_model: bool = True) -> dict[str, dict[str, int]]:
    """Counter increments for one request event, per rollup kind: key+model, key+end user, and
    end user+model.

    `known_model` is False when the model name is only something a client typed (not configured here
    and not accepted upstream): such names are counted together, so clients cannot mint rollup fields.
    """
    principal = _label(event.get("principal") or "-")
    model = _label(event.get("model") or "-") if known_model else "-"
    name = event.get("event")
    values = {
        "requests": 1,
        "input_tokens": int(event.get("input_tokens") or 0),
        "output_tokens": int(event.get("output_tokens") or 0),
        "cost_micros": round(float(event.get("cost") or 0) * 1_000_000),
    }
    if name in SECURITY_EVENTS:
        values[name] = 1
    elif int(event.get("status") or 0) >= 400:
        values["errors"] = 1
    by_model = {SEP.join((principal, model, m)): v for m, v in values.items() if v}
    out = {"model": by_model}
    if event.get("end_user"):
        user = _label(event["end_user"])
        out["user"] = {SEP.join((principal, user, m)): v for m, v in values.items() if v}
        out["user_model"] = {
            SEP.join((user, model, m)): v for m, v in values.items() if v and m in _PER_USER_MODEL
        }
    return out


def _rollup_buffers() -> dict[str, dict[str, dict[str, int]]]:
    return {kind: defaultdict(lambda: defaultdict(int)) for kind in _FAMILIES}


class MemoryUsageStore:
    """Per-replica store, used when there is no Redis. Lost on restart."""

    shared = False

    def __init__(self, retention_days: int, events_max: int, content_ttl: int = 7 * 86400) -> None:
        self._retention = retention_days
        self._rollups = _rollup_buffers()
        self._events: deque[dict] = deque(maxlen=events_max)
        self._last: dict[str, str] = {}
        self._content_ttl = content_ttl
        self._content: dict[str, tuple[float, dict]] = {}

    def record(self, event: dict, known_model: bool = True, content: dict | None = None) -> None:
        self._events.append(event)
        if content and event.get("request_id"):
            while len(self._content) >= _MEMORY_CONTENT_MAX:
                self._content.pop(next(iter(self._content)))
            self._content.setdefault(event["request_id"], (time.time() + self._content_ttl, content))
        if "status" not in event:  # admin events are not requests
            return
        hour = hour_key(datetime.now(UTC))
        for kind, fields in _increments(event, known_model).items():
            for field, value in fields.items():
                self._rollups[kind][hour][field] += value
        if event.get("principal"):
            self._last[event["principal"]] = event["ts"]
        models = self._rollups["model"]
        if len(models) > self._retention * 24 + 1:
            for stale in sorted(models)[: -self._retention * 24]:
                for data in self._rollups.values():
                    data.pop(stale, None)

    async def flush(self) -> None:
        return None

    async def rollups(self, kind: str, hours: list[str]) -> list[dict[str, int]]:
        return [dict(self._rollups[kind].get(h, {})) for h in hours]

    async def events(self, limit: int) -> list[dict]:
        return list(self._events)[-limit:][::-1]

    async def last_used(self) -> dict[str, str]:
        return dict(self._last)

    async def content(self, request_id: str) -> dict | None:
        expires, content = self._content.get(request_id, (0, None))
        if content is not None and expires < time.time():
            self._content.pop(request_id, None)
            return None
        return content


class RedisUsageStore:
    """Shared store. `record` only buffers; `flush` writes one pipeline."""

    shared = True

    def __init__(
        self, redis, retention_days: int, events_max: int, content_ttl: int = 7 * 86400, prefix: str = "mgw"
    ) -> None:
        self._redis = redis
        self._ttl = (retention_days + 1) * 86400
        self._events_max = events_max
        self._content_ttl = content_ttl
        self._prefix = prefix
        self._rollups = _rollup_buffers()
        self._events: list[dict] = []
        self._content: dict[str, dict] = {}
        self._last: dict[str, str] = {}
        self._warned = float("-inf")

    def record(self, event: dict, known_model: bool = True, content: dict | None = None) -> None:
        if len(self._events) < _PENDING_EVENTS_MAX:  # under a flood the totals stay exact; rows are sampled
            self._events.append(event)
        if content and event.get("request_id") and len(self._content) < _PENDING_CONTENT_MAX:
            self._content.setdefault(event["request_id"], content)
        if "status" not in event:
            return
        hour = hour_key(datetime.now(UTC))
        for kind, fields in _increments(event, known_model).items():
            for field, value in fields.items():
                self._rollups[kind][hour][field] += value
        if event.get("principal"):
            self._last[event["principal"]] = event["ts"]

    async def flush(self) -> None:
        if not (any(self._rollups.values()) or self._events or self._last or self._content):
            return
        rollups, events, last, content = self._rollups, self._events, self._last, self._content
        self._rollups = _rollup_buffers()
        self._events, self._last, self._content = [], {}, {}
        try:
            pipe = self._redis.pipeline(transaction=False)
            for kind, data in rollups.items():
                for hour, fields in data.items():
                    key = f"{self._prefix}:{_FAMILIES[kind]}:{hour}"
                    for field, value in fields.items():
                        pipe.hincrby(key, field, value)
                    pipe.expire(key, self._ttl)
            for event in events:
                pipe.xadd(
                    f"{self._prefix}:events",
                    {"e": json.dumps(event, separators=(",", ":"), default=str)},
                    maxlen=self._events_max,
                    approximate=True,
                )
            for request_id, text in content.items():
                # nx: a client can choose its request ID, and must not replace an earlier record
                pipe.set(f"{self._prefix}:c:{request_id}", json.dumps(text), ex=self._content_ttl, nx=True)
            if last:
                pipe.hset(f"{self._prefix}:last", mapping=last)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - keep the totals and try again on the next flush
            for kind, data in rollups.items():
                for hour, fields in data.items():
                    for field, value in fields.items():
                        self._rollups[kind][hour][field] += value
            self._events = (events + self._events)[:_PENDING_EVENTS_MAX]
            self._last = {**last, **self._last}
            self._content = {**content, **self._content}
            if time.monotonic() - self._warned > 60:
                self._warned = time.monotonic()
                log.warning("Could not write usage to Redis (%s); will retry", exc)

    async def rollups(self, kind: str, hours: list[str]) -> list[dict[str, int]]:
        pipe = self._redis.pipeline(transaction=False)
        for hour in hours:
            pipe.hgetall(f"{self._prefix}:{_FAMILIES[kind]}:{hour}")
        return [{k: int(v) for k, v in row.items()} for row in await pipe.execute()]

    async def events(self, limit: int) -> list[dict]:
        rows = await self._redis.xrevrange(f"{self._prefix}:events", count=limit)
        out = []
        for _, fields in rows:
            try:
                out.append(json.loads(fields["e"]))
            except (KeyError, ValueError):
                continue
        return out

    async def last_used(self) -> dict[str, str]:
        return await self._redis.hgetall(f"{self._prefix}:last")

    async def content(self, request_id: str) -> dict | None:
        raw = await self._redis.get(f"{self._prefix}:c:{request_id}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None
