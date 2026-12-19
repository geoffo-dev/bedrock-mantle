"""Usage history for the admin UI: hourly rollups per key / model / end user, and recent events.

Requests only touch process memory; a background task flushes the totals every few seconds, so the
load on Redis does not grow with traffic. Prompt and response text is never stored here.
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
_PER_USER = ("requests", "input_tokens", "output_tokens", "cost_micros")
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


def _increments(event: dict, known_model: bool = True) -> tuple[dict[str, int], dict[str, int]]:
    """(per key+model, per key+end user) counter increments for one request event.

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
    by_user: dict[str, int] = {}
    if event.get("end_user"):
        user = _label(event["end_user"])
        by_user = {SEP.join((principal, user, m)): v for m, v in values.items() if v and m in _PER_USER}
    return by_model, by_user


class MemoryUsageStore:
    """Per-replica store, used when there is no Redis. Lost on restart."""

    shared = False

    def __init__(self, retention_days: int, events_max: int) -> None:
        self._retention = retention_days
        self._models: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._users: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._events: deque[dict] = deque(maxlen=events_max)
        self._last: dict[str, str] = {}

    def record(self, event: dict, known_model: bool = True) -> None:
        self._events.append(event)
        if "status" not in event:  # admin events are not requests
            return
        hour = hour_key(datetime.now(UTC))
        by_model, by_user = _increments(event, known_model)
        for field, value in by_model.items():
            self._models[hour][field] += value
        for field, value in by_user.items():
            self._users[hour][field] += value
        if event.get("principal"):
            self._last[event["principal"]] = event["ts"]
        if len(self._models) > self._retention * 24 + 1:
            for stale in sorted(self._models)[: -self._retention * 24]:
                self._models.pop(stale, None)
                self._users.pop(stale, None)

    async def flush(self) -> None:
        return None

    async def rollups(self, kind: str, hours: list[str]) -> list[dict[str, int]]:
        source = self._models if kind == "model" else self._users
        return [dict(source.get(h, {})) for h in hours]

    async def events(self, limit: int) -> list[dict]:
        return list(self._events)[-limit:][::-1]

    async def last_used(self) -> dict[str, str]:
        return dict(self._last)


class RedisUsageStore:
    """Shared store. `record` only buffers; `flush` writes one pipeline."""

    shared = True

    def __init__(self, redis, retention_days: int, events_max: int, prefix: str = "mgw") -> None:
        self._redis = redis
        self._ttl = (retention_days + 1) * 86400
        self._events_max = events_max
        self._prefix = prefix
        self._models: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._users: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self._events: list[dict] = []
        self._last: dict[str, str] = {}
        self._warned = float("-inf")

    def record(self, event: dict, known_model: bool = True) -> None:
        if len(self._events) < _PENDING_EVENTS_MAX:  # under a flood the totals stay exact; rows are sampled
            self._events.append(event)
        if "status" not in event:
            return
        hour = hour_key(datetime.now(UTC))
        by_model, by_user = _increments(event, known_model)
        for field, value in by_model.items():
            self._models[hour][field] += value
        for field, value in by_user.items():
            self._users[hour][field] += value
        if event.get("principal"):
            self._last[event["principal"]] = event["ts"]

    async def flush(self) -> None:
        if not (self._models or self._users or self._events or self._last):
            return
        models, users, events, last = self._models, self._users, self._events, self._last
        self._models = defaultdict(lambda: defaultdict(int))
        self._users = defaultdict(lambda: defaultdict(int))
        self._events, self._last = [], {}
        try:
            pipe = self._redis.pipeline(transaction=False)
            for family, data in (("u", models), ("uu", users)):
                for hour, fields in data.items():
                    key = f"{self._prefix}:{family}:{hour}"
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
            if last:
                pipe.hset(f"{self._prefix}:last", mapping=last)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - keep the totals and try again on the next flush
            for target, data in ((self._models, models), (self._users, users)):
                for hour, fields in data.items():
                    for field, value in fields.items():
                        target[hour][field] += value
            self._events = (events + self._events)[:_PENDING_EVENTS_MAX]
            self._last = {**last, **self._last}
            if time.monotonic() - self._warned > 60:
                self._warned = time.monotonic()
                log.warning("Could not write usage to Redis (%s); will retry", exc)

    async def rollups(self, kind: str, hours: list[str]) -> list[dict[str, int]]:
        family = "u" if kind == "model" else "uu"
        pipe = self._redis.pipeline(transaction=False)
        for hour in hours:
            pipe.hgetall(f"{self._prefix}:{family}:{hour}")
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
