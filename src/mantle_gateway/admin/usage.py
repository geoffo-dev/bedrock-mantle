"""Usage summaries read from the usage store, for the admin dashboard and the key portal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException

from ..security.core import Security
from ..security.usage_store import METRICS, SECURITY_EVENTS, SEP, hours_between

RANGES = {"24h": (24, "hour"), "7d": (24 * 7, "hour"), "30d": (24 * 30, "day")}


def _parts(field: str) -> tuple[str, str, str]:
    """(key, model or end user, metric) of a rollup field; a malformed field counts for nothing."""
    parts = field.split(SEP)
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 else ("", "", "")


def blank() -> dict:
    return dict.fromkeys(METRICS, 0)


async def summarize(
    security: Security, range_name: str, principal: str | None = None, visible: set[str] | None = None
) -> dict:
    """Totals, time series and rankings. `visible` limits everything to those keys; `principal`
    narrows the totals, series, models and end users to one key while still ranking all visible keys."""
    if range_name not in RANGES:
        raise HTTPException(status_code=400, detail="range must be one of 24h, 7d, 30d")
    count, bucket = RANGES[range_name]
    end = datetime.now(UTC)
    hours = hours_between(end - timedelta(hours=count - 1), end)
    await security.usage.flush()
    model_rows = await security.usage.rollups("model", hours)
    user_rows = await security.usage.rollups("user", hours)

    totals, series, keys, models, users = blank(), {}, {}, {}, {}
    for hour, row in zip(hours, model_rows, strict=True):
        stamp = datetime.strptime(hour, "%Y%m%d%H").replace(tzinfo=UTC)
        if bucket == "day":
            stamp = stamp.replace(hour=0)
        point = series.setdefault(stamp.isoformat(), blank())
        for field, value in row.items():
            key_id, model, metric = _parts(field)
            if metric not in totals or (visible is not None and key_id not in visible):
                continue
            keys.setdefault(key_id, blank())[metric] += value
            if principal is not None and key_id != principal:
                continue
            totals[metric] += value
            point[metric] += value
            models.setdefault(model, blank())[metric] += value
    for row in user_rows:
        for field, value in row.items():
            key_id, user, metric = _parts(field)
            if metric not in totals:
                continue
            if visible is not None and key_id not in visible:
                continue
            if principal is None or key_id == principal:
                users.setdefault((key_id, user), blank())[metric] += value

    def ranked(data: dict, label) -> list[dict]:
        rows = [{**label(k), **v} for k, v in data.items()]
        return sorted(
            rows, key=lambda r: (r["input_tokens"] + r["output_tokens"], r["requests"]), reverse=True
        )

    return {
        "range": range_name,
        "bucket": bucket,
        "totals": totals,
        "series": [{"t": t, **v} for t, v in sorted(series.items())],
        "keys": ranked(keys, lambda k: {"principal": k}),
        "models": ranked(models, lambda m: {"model": m}),
        "users": ranked(users, lambda ku: {"principal": ku[0], "end_user": ku[1]})[:200],
        "security_events": list(SECURITY_EVENTS),
        # Spend is an estimate from the prices in models.yaml; `priced` says whether any are set.
        "currency": security.currency,
        "priced": security.priced,
    }
