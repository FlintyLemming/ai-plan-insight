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
# Upstreams that derive a reset time from "seconds remaining" wobble by under a second.
RESET_JITTER = 5.0
# Antigravity floors a new window's start to the minute.
RESET_SLACK = 60.0
# Smallest drop, as a fraction of the window, that can be a give-back rather
# than a recomputed reading: Antigravity oscillates by under 2% of its window,
# while resetting Claude's Fable window took 49% off the weekly total at once.
GIVE_BACK_MIN = 0.05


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


def _expired(sample: _Sample) -> bool:
    return sample.reset_at is not None and sample.reset_at < sample.at - RESET_JITTER


def _same_window(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= RESET_JITTER


def _gave_back(samples: list[_Sample], index: int) -> bool:
    """Whether the drop from samples[index] to the next reading is a give-back.

    A dip that climbs back is the upstream recomputing the same window
    (Antigravity); one that stays down is the upstream handing quota back
    without moving the reset time (resetting Claude's model-scoped window also
    lowers the weekly total). The newest reading has nothing after it to prove
    either way, so it stays a dip.
    """
    previous, dropped = samples[index], samples[index + 1]
    if previous.used - dropped.used < dropped.quota * GIVE_BACK_MIN:
        return False
    proven = False
    for later in samples[index + 2:]:
        if not _same_window(later.reset_at, dropped.reset_at):
            break
        proven = True
        if later.used >= previous.used:
            return False
    return proven


@dataclass
class _Cycle:
    """Today's observation of one quota window, counted as net growth.

    Net growth, not a sum of increments: some upstreams (Antigravity) report
    the same window lower and then higher again, and the latest reading is the
    one the card shows as the window's total.
    """
    base: float
    last: float
    # First reading after midnight, for a base taken before it: a lower bound
    # must not include growth that may belong to yesterday.
    after_midnight: float | None = None
    after_midnight_at: float | None = None

    def consumed(self, lower_bound: bool) -> float:
        base = self.after_midnight if lower_bound and self.after_midnight is not None else self.base
        return self.last - base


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
    if latest.at < midnight or _expired(latest):
        result.reason = "stale"
        return result
    baseline_index = 0
    for index, sample in enumerate(samples):
        if sample.at <= midnight:
            baseline_index = index
    samples = samples[baseline_index:]
    baseline = samples[0]
    baseline_at = baseline.at
    partial = baseline.at > midnight
    estimated = baseline.at < midnight
    reason = "missing_baseline" if partial else None
    reset = False
    # Whether a lower bound rests on anything observed today.
    evidence = False
    closed: list[_Cycle] = []
    cycle = _Cycle(base=baseline.used, last=baseline.used)

    cycle_start = baseline.reset_at - WEEK_SECONDS if baseline.reset_at is not None else None
    if cycle_start is not None and midnight - RESET_JITTER <= cycle_start <= baseline.at + RESET_JITTER:
        # The window began today, so everything it has counted is today's.
        cycle.base = 0.0
        evidence = True
        baseline_at = max(cycle_start, midnight)
        partial = cycle_start > midnight + RESET_JITTER
        estimated = False
        reset = partial
        reason = "reset" if partial else None

    for index, (previous, sample) in enumerate(zip(samples, samples[1:])):
        if sample.quota != previous.quota:
            result.reason = "quota_changed"
            return result
        if _same_window(previous.reset_at, sample.reset_at):
            if _expired(sample):
                result.reason = "stale"
                return result
            if sample.used < previous.used and _gave_back(samples, index):
                # What the window counted before the give-back is still today's
                # consumption; the dropped amount was never consumed.
                if previous.at < midnight <= sample.at:
                    # The closed cycle holds nothing observed after midnight.
                    cycle.after_midnight, cycle.after_midnight_at = previous.used, previous.at
                closed.append(cycle)
                cycle = _Cycle(base=sample.used, last=sample.used)
                if sample.at >= midnight:
                    evidence = True
                reset = True
                partial = True
                reason = "reset"
                continue
            if previous.at >= midnight:
                evidence = True
            elif sample.at >= midnight:
                cycle.after_midnight, cycle.after_midnight_at = sample.used, sample.at
                # Growth across midnight is the only part that may be yesterday's.
                estimated = estimated and sample.used != previous.used
            cycle.last = sample.used
            continue
        start = sample.reset_at - WEEK_SECONDS if sample.reset_at is not None else None
        # A new window must have opened between the two samples.
        if (previous.reset_at is None or start is None
                or not previous.at - RESET_SLACK <= start <= sample.at + RESET_JITTER):
            result.reason = "window_changed"
            return result
        if start < midnight - RESET_JITTER:
            # The new window also counted yesterday: only its later growth is today's.
            closed = []
            cycle = _Cycle(base=sample.used, last=sample.used)
            partial = True
            reason = "missing_baseline"
            baseline_at = sample.at
            continue
        if start <= midnight + RESET_JITTER:
            closed = []
            cycle = _Cycle(base=0.0, last=sample.used)
            partial = False
            reason = None
            estimated = False
            evidence = True
            baseline_at = midnight
            continue
        closed.append(cycle)
        cycle = _Cycle(base=0.0, last=sample.used)
        evidence = True
        if previous.at < midnight:
            # Nothing grew across midnight: the old window ends at its last reading.
            estimated = False
        if previous.used == 0 and previous.reset_at > sample.at + RESET_JITTER:
            # An empty window rolling forward (Antigravity restamps an unused
            # window's reset to now + 7 days) holds nothing to lose.
            continue
        reset = True
        # The old window's use after the previous sample is unknown, unless it
        # was due to end by then; an early reset never announces its moment.
        scheduled = previous.reset_at <= sample.at + RESET_JITTER
        partial = partial or not (scheduled and previous.at >= previous.reset_at - RESET_JITTER)
        reason = "reset" if partial else None

    cycles = [*closed, cycle]
    parts = [c.consumed(partial) for c in cycles]
    if any(part < -1e-9 for part in parts):
        result.reason = "counter_decreased"
        return result
    if partial and not evidence:
        return result
    if partial and cycles[0].after_midnight_at is not None:
        baseline_at = cycles[0].after_midnight_at
    consumed = max(0.0, sum(parts))
    segment = max(0.0, parts[-1])
    result.status = "partial" if partial else "ok"
    result.baseline_at = _iso(baseline_at)
    result.estimated = estimated and not partial
    result.reset = reset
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
