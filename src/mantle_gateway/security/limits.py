"""Rate limits and quotas per principal.

Fixed windows (one minute, one UTC day) keep this to a single counter per limit. Counters live in
process memory by default, so each replica enforces its own limit; with REDIS_URL they are shared and
exact across replicas. Concurrency is always counted per replica, so a crashed pod cannot leak slots.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

from .config import Limits

log = logging.getLogger(__name__)

MINUTE, DAY = 60, 86400


@dataclass(frozen=True)
class Denial:
    limit: str  # requests_per_minute | tokens_per_minute | tokens_per_day | concurrent
    retry_after: int


class LimiterUnavailable(RuntimeError):
    pass


def _windows(now: float) -> tuple[int, int]:
    return int(now // MINUTE), int(now // DAY)


def _retry(now: float, window: int) -> int:
    return max(1, int(window - now % window))


class MemoryLimiter:
    def __init__(self) -> None:
        self._counts: dict[tuple[str, str], tuple[int, int]] = {}  # (principal, kind) -> (window, count)

    def _get(self, pid: str, kind: str, window: int) -> int:
        win, count = self._counts.get((pid, kind), (window, 0))
        return count if win == window else 0

    def _add(self, pid: str, kind: str, window: int, amount: int) -> int:
        count = self._get(pid, kind, window) + amount
        self._counts[(pid, kind)] = (window, count)
        return count

    async def acquire(self, pid: str, limits: Limits) -> Denial | None:
        now = time.time()
        minute, day = _windows(now)
        if limits.tokens_per_minute is not None and self._get(pid, "t", minute) >= limits.tokens_per_minute:
            return Denial("tokens_per_minute", _retry(now, MINUTE))
        if limits.tokens_per_day is not None and self._get(pid, "d", day) >= limits.tokens_per_day:
            return Denial("tokens_per_day", _retry(now, DAY))
        if limits.requests_per_minute is not None and (
            self._add(pid, "r", minute, 1) > limits.requests_per_minute
        ):
            return Denial("requests_per_minute", _retry(now, MINUTE))
        return None

    async def debit(self, pid: str, limits: Limits, tokens: int) -> None:
        minute, day = _windows(time.time())
        if limits.tokens_per_minute is not None:
            self._add(pid, "t", minute, tokens)
        if limits.tokens_per_day is not None:
            self._add(pid, "d", day, tokens)

    async def aclose(self) -> None:
        return None


# KEYS: requests, minute-tokens, day-tokens.  ARGV: rpm, tpm, tpd (0 = unlimited).
# Returns 0 = allowed, 1 = requests/min, 2 = tokens/min, 3 = tokens/day.
_ACQUIRE_LUA = """
local tpm, tpd, rpm = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[1])
if tpm > 0 and tonumber(redis.call('GET', KEYS[2]) or '0') >= tpm then return 2 end
if tpd > 0 and tonumber(redis.call('GET', KEYS[3]) or '0') >= tpd then return 3 end
if rpm > 0 then
  local r = redis.call('INCR', KEYS[1])
  if r == 1 then redis.call('EXPIRE', KEYS[1], 120) end
  if r > rpm then return 1 end
end
return 0
"""


class RedisLimiter:
    """Shared counters in Redis: one script call per request, one pipeline when usage is known.

    On a Redis error it falls back to per-replica memory counters (fail open) or raises
    LimiterUnavailable (fail closed), as configured.
    """

    def __init__(self, client, fail_open: bool = True, on_error=None, prefix: str = "mgw") -> None:
        self._redis = client
        self._script = client.register_script(_ACQUIRE_LUA)
        self._fail_open = fail_open
        self._fallback = MemoryLimiter()
        self._on_error = on_error
        self._prefix = prefix
        self._last_warned = 0.0

    def _keys(self, pid: str, now: float) -> tuple[str, str, str]:
        minute, day = _windows(now)
        base = f"{self._prefix}:{{{pid}}}"  # hash tag keeps a principal's keys on one cluster slot
        return f"{base}:r:{minute}", f"{base}:t:{minute}", f"{base}:d:{day}"

    def _failed(self, exc: Exception) -> None:
        if self._on_error:
            self._on_error()
        if time.monotonic() - self._last_warned > 30:
            self._last_warned = time.monotonic()
            mode = "using per-replica limits" if self._fail_open else "rejecting requests"
            log.warning("Rate-limit store unavailable (%s); %s", exc, mode)
        if not self._fail_open:
            raise LimiterUnavailable("Rate-limit store unavailable") from exc

    async def acquire(self, pid: str, limits: Limits) -> Denial | None:
        now = time.time()
        try:
            code = int(
                await self._script(
                    keys=list(self._keys(pid, now)),
                    args=[
                        limits.requests_per_minute or 0,
                        limits.tokens_per_minute or 0,
                        limits.tokens_per_day or 0,
                    ],
                )
            )
        except LimiterUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - any store failure follows the fail-open/closed policy
            self._failed(exc)
            return await self._fallback.acquire(pid, limits)
        if code == 0:
            return None
        if code == 3:
            return Denial("tokens_per_day", _retry(now, DAY))
        return Denial("requests_per_minute" if code == 1 else "tokens_per_minute", _retry(now, MINUTE))

    async def debit(self, pid: str, limits: Limits, tokens: int) -> None:
        _, tkey, dkey = self._keys(pid, time.time())
        try:
            pipe = self._redis.pipeline(transaction=False)
            if limits.tokens_per_minute is not None:
                pipe.incrby(tkey, tokens)
                pipe.expire(tkey, 2 * MINUTE)
            if limits.tokens_per_day is not None:
                pipe.incrby(dkey, tokens)
                pipe.expire(dkey, 2 * DAY)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - accounting must never fail a finished request
            try:
                self._failed(exc)
            except LimiterUnavailable:
                return
            await self._fallback.debit(pid, limits, tokens)

    async def aclose(self) -> None:
        await self._redis.aclose()


def redis_limiter_from_url(url: str, fail_open: bool, on_error=None) -> RedisLimiter:
    try:
        from redis.asyncio import Redis
    except ImportError as exc:  # pragma: no cover - the image ships with the redis extra
        raise RuntimeError(
            "REDIS_URL is set but the 'redis' package is missing (install the redis extra)"
        ) from exc
    client = Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5, decode_responses=True)
    return RedisLimiter(client, fail_open, on_error)


class ConcurrencyGate:
    """In-flight requests per principal, on this replica."""

    def __init__(self) -> None:
        self._active: dict[str, int] = {}

    def acquire(self, pid: str, limit: int | None) -> bool:
        if limit is None:
            return True
        current = self._active.get(pid, 0)
        if current >= limit:
            return False
        self._active[pid] = current + 1
        return True

    def release(self, pid: str) -> None:
        current = self._active.get(pid, 0)
        if current <= 1:
            self._active.pop(pid, None)
        else:
            self._active[pid] = current - 1


class FailureThrottle:
    """Counts authentication failures per client address per minute (on this replica)."""

    def __init__(self, limit: int, max_entries: int = 50_000) -> None:
        self.limit = limit
        self._max = max_entries
        self._counts: dict[str, tuple[int, int]] = {}

    def blocked(self, ip: str | None) -> int | None:
        """Seconds to wait if this address has used up its failures, else None."""
        if not self.limit or not ip:
            return None
        now = time.time()
        win, count = self._counts.get(ip, (0, 0))
        if win == int(now // MINUTE) and count >= self.limit:
            return _retry(now, MINUTE)
        return None

    def record(self, ip: str | None) -> None:
        if not self.limit or not ip:
            return
        minute = int(time.time() // MINUTE)
        if len(self._counts) >= self._max:
            self._counts = {k: v for k, v in self._counts.items() if v[0] == minute}
            if len(self._counts) >= self._max:
                self._counts.clear()
        win, count = self._counts.get(ip, (minute, 0))
        self._counts[ip] = (minute, count + 1 if win == minute else 1)


def spawn(coro, tasks: set) -> None:
    """Run a coroutine in the background, keeping a reference until it finishes."""
    task = asyncio.ensure_future(coro)
    tasks.add(task)
    task.add_done_callback(tasks.discard)
