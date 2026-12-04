from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .api_schemas import DailyQuotaUsageResponse, LimitResponse, UsageResponse
from .models import WEEK_SECONDS

BEIJING = timezone(timedelta(hours=8))
RETENTION_SECONDS = 48 * 3600
BASELINE_MAX_AGE = 3600


def init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS provider_quota_history (
            instance_id TEXT NOT NULL,
            type TEXT NOT NULL,
            mode TEXT NOT NULL,
            window_key TEXT NOT NULL,
            recorded_at REAL NOT NULL,
            used REAL NOT NULL,
            quota REAL NOT NULL,
            reset_at REAL,
            PRIMARY KEY (instance_id, type, mode, window_key, recorded_at)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quota_history_recorded "
        "ON provider_quota_history(recorded_at)"
    )
    prune(conn, datetime.now(timezone.utc).timestamp())


def prune(conn: sqlite3.Connection, now: float) -> None:
    conn.execute(
        "DELETE FROM provider_quota_history WHERE recorded_at < ?",
        (now - RETENTION_SECONDS,),
    )


def window_key(limit: LimitResponse) -> str:
    return json.dumps([limit.duration, limit.time_unit, limit.limit_type], ensure_ascii=False)


def supports_daily_usage(type_name: str, limit: LimitResponse) -> bool:
    if type_name == "sub2api":
        return limit.duration == 7 and limit.time_unit == "周 (USD)" and _numbers(limit) is not None
    if type_name == "antigravity":
        return limit.window_seconds == WEEK_SECONDS and limit.time_unit in {
            "Gemini 模型 · 周", "Claude 模型 · 周",
        }
    return type_name in {"claude", "bigmodel", "bigmodel_international"} and limit.window_seconds == WEEK_SECONDS


def _numbers(limit: LimitResponse) -> tuple[float, float] | None:
    try:
        used = float(limit.used)
        quota = 100.0 if limit.limit_type == "PERCENT" else float(limit.limit)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(used) or not math.isfinite(quota) or used < 0 or quota <= 0:
        return None
    return used, quota


def _reset_timestamp(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt.timestamp() if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def record(
    conn: sqlite3.Connection,
    instance_id: str,
    type_name: str,
    mode: str,
    usage: UsageResponse,
    recorded_at: str,
) -> None:
    timestamp = datetime.fromisoformat(recorded_at).timestamp()
    prune(conn, timestamp)
    if usage.error:
        return
    rows = []
    for limit in usage.limits:
        numbers = _numbers(limit)
        if numbers is not None:
            rows.append((
                instance_id, type_name, mode, window_key(limit), timestamp,
                *numbers, _reset_timestamp(limit.reset_time),
            ))
    conn.executemany(
        "INSERT INTO provider_quota_history "
        "(instance_id, type, mode, window_key, recorded_at, used, quota, reset_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
        rows,
    )


@dataclass(frozen=True)
class _Sample:
    at: float
    used: float
    quota: float
    reset_at: float | None


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, BEIJING).isoformat()


def unavailable(now: datetime, reason: str = "storage_unavailable") -> DailyQuotaUsageResponse:
    return DailyQuotaUsageResponse(
        date=now.astimezone(BEIJING).date().isoformat(),
        status="unavailable",
        reason=reason,
    )


def _calculate(
    samples: list[_Sample], limit: LimitResponse, now: datetime,
) -> DailyQuotaUsageResponse:
    result = unavailable(now, "missing_baseline")
    if not samples:
        return result
    latest = samples[-1]
    result.updated_at = _iso(latest.at)
    numbers = _numbers(limit)
    if numbers is None or numbers != (latest.used, latest.quota) or _reset_timestamp(limit.reset_time) != latest.reset_at:
        result.reason = "storage_unavailable"
        return result

    midnight = now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    if latest.at < midnight or (latest.reset_at is not None and latest.reset_at < latest.at):
        result.reason = "stale"
        return result
    baseline_index = 0
    for index, sample in enumerate(samples):
        if sample.at <= midnight:
            baseline_index = index
    samples = samples[baseline_index:]
    baseline = samples[0]
    result.baseline_at = _iso(baseline.at)
    partial = baseline.at > midnight
    result.estimated = baseline.at < midnight
    consumed = 0.0
    segment = 0.0
    boundary_delta = 0.0
    boundary_in_segment = 0.0
    boundary_sample = None
    reason = "missing_baseline" if partial else None

    cycle_start = baseline.reset_at - WEEK_SECONDS if baseline.reset_at is not None else None
    if cycle_start is not None and midnight <= cycle_start <= baseline.at:
        consumed = segment = baseline.used
        result.baseline_at = _iso(cycle_start)
        partial = cycle_start > midnight
        result.estimated = False
        result.reset = partial
        reason = "reset" if partial else None
    elif len(samples) == 1 and partial:
        return result

    for previous, sample in zip(samples, samples[1:]):
        if sample.quota != previous.quota:
            result.reason = "quota_changed"
            return result
        if sample.reset_at != previous.reset_at:
            known_reset = (
                previous.reset_at is not None and sample.reset_at is not None
                and math.isclose(sample.reset_at - previous.reset_at, WEEK_SECONDS, rel_tol=0, abs_tol=1e-6)
                and previous.at <= previous.reset_at <= sample.at
            )
            if not known_reset:
                result.reason = "window_changed"
                return result
            if previous.reset_at < midnight:
                consumed = segment = 0.0
                partial = True
                reason = "missing_baseline"
                result.baseline_at = _iso(sample.at)
            elif previous.reset_at == midnight:
                consumed = segment = sample.used
                partial = False
                reason = None
                result.estimated = False
                result.baseline_at = _iso(midnight)
            else:
                consumed += sample.used
                segment = sample.used
                boundary_in_segment = 0.0
                # The final pre-reset consumption is unknown between successful samples.
                partial = partial or previous.at != previous.reset_at
                result.reset = True
                reason = "reset" if partial else None
            continue
        if sample.reset_at is not None and sample.reset_at < sample.at:
            result.reason = "stale"
            return result
        delta = sample.used - previous.used
        if delta < -1e-9:
            result.reason = "counter_decreased"
            return result
        consumed += max(0.0, delta)
        segment += max(0.0, delta)
        if previous.at < midnight <= sample.at:
            boundary_delta = boundary_in_segment = max(0.0, delta)
            boundary_sample = sample.at

    if partial and boundary_sample is not None:
        # A lower bound cannot include consumption that may belong to yesterday.
        consumed -= boundary_delta
        segment -= boundary_in_segment
        result.baseline_at = _iso(boundary_sample)
        result.estimated = False
    result.status = "partial" if partial else "ok"
    result.estimated = result.estimated and not partial
    result.used = round(consumed, 10)
    result.percent = round(consumed / latest.quota * 100, 10)
    result.segment_percent = round(min(segment, latest.used) / latest.quota * 100, 10)
    result.reason = reason or ("stale" if now.timestamp() - latest.at > BASELINE_MAX_AGE else None)
    return result


def daily_usage(
    conn: sqlite3.Connection,
    instance_id: str,
    type_name: str,
    mode: str,
    limits: list[LimitResponse],
    now: datetime,
) -> dict[str, DailyQuotaUsageResponse]:
    midnight = now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    result = {}
    for limit in limits:
        if not supports_daily_usage(type_name, limit):
            continue
        key = window_key(limit)
        rows = conn.execute(
            "SELECT recorded_at, used, quota, reset_at FROM provider_quota_history "
            "WHERE instance_id = ? AND type = ? AND mode = ? AND window_key = ? "
            "AND recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
            (instance_id, type_name, mode, key, midnight - BASELINE_MAX_AGE, now.timestamp()),
        ).fetchall()
        result[key] = _calculate([_Sample(*row) for row in rows], limit, now)
    return result
