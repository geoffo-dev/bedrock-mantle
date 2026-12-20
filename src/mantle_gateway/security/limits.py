"""Rate limits and quotas per principal.

Fixed windows (one minute, one UTC day, one UTC calendar month for budgets) keep this to a single
counter per limit. Counters live in process memory by default, so each replica enforces its own limit;
with REDIS_URL they are shared and exact across replicas. Concurrency is always counted per replica,
so a crashed pod cannot leak slots.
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
    limit: str  # requests_per_minute | tokens_per_minute | tokens_per_day | budget_per_month | concurrent
    retry_after: int


class LimiterUnavailable(RuntimeError):
    pass


def _windows(now: float) -> tuple[int, int]:
    return int(now // MINUTE), int(now // DAY)


def _retry(now: float, window: int) -> int:
    return max(1, int(window - now % window))


def _month(now: float) -> str:
    return time.strftime("%Y%m", time.gmtime(now))


def _micros(budget: float | None) -> int:
    """A budget in currency units as millionths; -1 = no budget. A zero budget allows nothing."""
    return -1 if budget is None else round(budget * 1_000_000)


_BUDGET_RETRY = 3600  # a budget frees up next month; ask clients to come back hourly at most


class MemoryLimiter:
    def __init__(self) -> None:
        self._counts: dict[tuple[str, str], tuple[int | str, int]] = {}  # (principal, kind) -> (window, n)

    def _get(self, pid: str, kind: str, window: int | str) -> int:
        win, count = self._counts.get((pid, kind), (window, 0))
        return count if win == window else 0

    def _add(self, pid: str, kind: str, window: int | str, amount: int) -> int:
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
        budget = _micros(limits.budget_per_month)
        if budget >= 0 and self._get(pid, "b", _month(now)) >= budget:
            return Denial("budget_per_month", _BUDGET_RETRY)
        if limits.requests_per_minute is not None and (
            self._add(pid, "r", minute, 1) > limits.requests_per_minute
        ):
            return Denial("requests_per_minute", _retry(now, MINUTE))
        return None

    async def debit(self, pid: str, limits: Limits, tokens: int, cost_micros: int = 0) -> None:
        now = time.time()
        minute, day = _windows(now)
        if limits.tokens_per_minute is not None:
            self._add(pid, "t", minute, tokens)
        if limits.tokens_per_day is not None:
            self._add(pid, "d", day, tokens)
        if limits.budget_per_month is not None and cost_micros:
            self._add(pid, "b", _month(now), cost_micros)

    async def spent(self, pid: str) -> int:
        """Millionths of the currency charged against this month's budget so far."""
        return self._get(pid, "b", _month(time.time()))

    async def aclose(self) -> None:
        return None


# KEYS: requests, minute-tokens, day-tokens, month-spend.
# ARGV: rpm, tpm, tpd (0 = unlimited), budget in millionths (-1 = none).
# Returns 0 = allowed, 1 = requests/min, 2 = tokens/min, 3 = tokens/day, 4 = budget/month.
_ACQUIRE_LUA = """
local tpm, tpd, rpm, budget = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[1]), tonumber(ARGV[4])
if tpm > 0 and tonumber(redis.call('GET', KEYS[2]) or '0') >= tpm then return 2 end
if tpd > 0 and tonumber(redis.call('GET', KEYS[3]) or '0') >= tpd then return 3 end
if budget >= 0 and tonumber(redis.call('GET', KEYS[4]) or '0') >= budget then return 4 end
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
        self._last_warned = float("-inf")

    def _keys(self, pid: str, now: float) -> tuple[str, str, str, str]:
        minute, day = _windows(now)
        base = f"{self._prefix}:{{{pid}}}"  # hash tag keeps a principal's keys on one cluster slot
        return f"{base}:r:{minute}", f"{base}:t:{minute}", f"{base}:d:{day}", f"{base}:b:{_month(now)}"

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
                        _micros(limits.budget_per_month),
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
        if code == 4:
            return Denial("budget_per_month", _BUDGET_RETRY)
        return Denial("requests_per_minute" if code == 1 else "tokens_per_minute", _retry(now, MINUTE))

    async def debit(self, pid: str, limits: Limits, tokens: int, cost_micros: int = 0) -> None:
        _, tkey, dkey, bkey = self._keys(pid, time.time())
        try:
            pipe = self._redis.pipeline(transaction=False)
            if limits.tokens_per_minute is not None:
                pipe.incrby(tkey, tokens)
                pipe.expire(tkey, 2 * MINUTE)
            if limits.tokens_per_day is not None:
                pipe.incrby(dkey, tokens)
                pipe.expire(dkey, 2 * DAY)
            if limits.budget_per_month is not None and cost_micros:
                pipe.incrby(bkey, cost_micros)
                pipe.expire(bkey, 40 * DAY)
            await pipe.execute()
        except Exception as exc:  # noqa: BLE001 - accounting must never fail a finished request
            try:
                self._failed(exc)
            except LimiterUnavailable:
                return
            await self._fallback.debit(pid, limits, tokens, cost_micros)

    async def spent(self, pid: str) -> int:
        try:
            return int(await self._redis.get(self._keys(pid, time.time())[3]) or 0)
        except Exception:  # noqa: BLE001 - a display value; the fallback holds what was charged locally
            return await self._fallback.spent(pid)

    async def aclose(self) -> None:
        return None  # the client is shared and closed by its owner


def redis_from_url(url: str):
    try:
        from redis.asyncio import Redis
    except ImportError as exc:  # pragma: no cover - the image ships with the redis extra
        raise RuntimeError(
            "REDIS_URL is set but the 'redis' package is missing (install the redis extra)"
        ) from exc
    return Redis.from_url(url, socket_timeout=0.5, socket_connect_timeout=0.5, decode_responses=True)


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
