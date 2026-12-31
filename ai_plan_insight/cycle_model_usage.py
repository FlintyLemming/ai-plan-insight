"""Current-cycle per-model token usage for eligible weekly subscription limits.

Computes total 5-category token usage from `usage_event` within the active
weekly cycle `[cycle_end - window_seconds, cycle_end)` for:
  - Claude weekly limits (`type_name == "claude"`, `window_seconds == WEEK_SECONDS`)
  - Antigravity Gemini weekly limits (`type_name == "antigravity"`,
    `window_seconds == WEEK_SECONDS`, `time_unit == "Gemini 模型 · 周"`)

Model family classification runs on the raw `model_id` BEFORE alias lookup so
custom aliases that omit the family name still match accurately, while
non-matching models aliased to a family name are never misclassified.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Iterable, Literal, Mapping, Sequence

from . import usage_store
from .api_schemas import (
    CycleModelUsageItem,
    CycleModelUsageResponse,
    LimitResponse,
)
from .models import WEEK_SECONDS

Family = Literal["claude", "gemini"]

GEMINI_WEEKLY_TIME_UNIT = "Gemini 模型 · 周"

_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CLAUDE_RE = re.compile(r"(?:^|[^a-z0-9])claude(?:$|[^a-z])")
_GEMINI_RE = re.compile(r"(?:^|[^a-z0-9])gemini(?:$|[^a-z])")


def cycle_usage_family(type_name: str, limit: LimitResponse) -> Family | None:
    """Return the model family for an eligible weekly subscription limit, or None."""
    if limit.window_seconds != WEEK_SECONDS:
        return None
    if type_name == "claude":
        return "claude"
    if type_name == "antigravity" and limit.time_unit == GEMINI_WEEKLY_TIME_UNIT:
        return "gemini"
    return None


def parse_reset_time(value: str | None) -> datetime | None:
    """Parse an offset-aware ISO-8601 reset timestamp; reject missing/naive/invalid."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt


def cycle_window(
    limit: LimitResponse,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """Compute `(cycle_start, cycle_end)` when `now` falls within the active cycle.

    Matches `windowElapsedPercent` in `index.html`: requires positive
    `window_seconds`, a valid offset-aware `reset_time`, and
    `cycle_start <= now <= cycle_end`.
    """
    ws = limit.window_seconds
    if ws is None or isinstance(ws, bool) or ws <= 0:
        return None
    cycle_end = parse_reset_time(limit.reset_time)
    if cycle_end is None:
        return None
    try:
        cycle_start = cycle_end - timedelta(seconds=ws)
    except OverflowError:
        return None
    ref = now.astimezone() if now.tzinfo is None else now
    if not (cycle_start <= ref <= cycle_end):
        return None
    return cycle_start, cycle_end


def classify_model_family(raw_model_id: str) -> Family | None:
    """Classify a raw `model_id` into `"claude"`, `"gemini"`, or `None`.

    Inspects the leaf segment after any `/` namespace prefix so client/proxy
    namespaces (e.g. `claude-code/gpt-4o`) never misclassify unrelated models,
    while vendor-prefixed IDs (`anthropic/claude-...`, `bedrock/anthropic.claude-...`,
    `vertex_ai/claude-...`, `google/gemini-...`, `models/gemini-...`,
    `antigravity/gemini-...`, `us.anthropic.claude-...`, `cursor-claude-...`)
    classify cleanly.
    """
    if not raw_model_id or not isinstance(raw_model_id, str):
        return None
    text = raw_model_id.strip().lower()
    if not text:
        return None
    leaf = text.rsplit("/", 1)[-1]
    if not leaf:
        return None
    is_claude = bool(_CLAUDE_RE.search(leaf))
    is_gemini = bool(_GEMINI_RE.search(leaf))
    if is_claude and not is_gemini:
        return "claude"
    if is_gemini and not is_claude:
        return "gemini"
    return None


def _to_epoch_ms(dt: datetime) -> int:
    delta = dt.astimezone(timezone.utc) - _EPOCH_UTC
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def aggregate_family_models(
    raw_rows: Iterable[tuple[str, int]],
    family: Family,
    alias_lookup: Mapping[str, str] | None = None,
) -> list[CycleModelUsageItem]:
    """Filter raw `(model_id, total_tokens)` by family, alias-merge, and sort."""
    aliases = alias_lookup or {}
    merged: dict[str, int] = {}
    for raw_model_id, total_tokens in raw_rows:
        tokens = int(total_tokens)
        if tokens <= 0:
            continue
        if classify_model_family(raw_model_id) != family:
            continue
        label = aliases.get(raw_model_id, raw_model_id)
        merged[label] = merged.get(label, 0) + tokens
    return [
        CycleModelUsageItem(model=label, total_tokens=total)
        for label, total in sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))
        if total > 0
    ]


def cycle_model_usage_for_limit(
    conn: sqlite3.Connection,
    type_name: str,
    limit: LimitResponse,
    alias_lookup: Mapping[str, str] | None,
    now: datetime,
    *,
    source_ids: Sequence[str] | None = None,
) -> CycleModelUsageResponse | None:
    """Compute current-cycle per-model usage for one limit, or `None` if ineligible/inactive."""
    family = cycle_usage_family(type_name, limit)
    if family is None:
        return None
    window = cycle_window(limit, now)
    if window is None:
        return None
    cycle_start, cycle_end = window
    raw_rows = usage_store.query_model_usage_in_window(
        conn,
        _to_epoch_ms(cycle_start),
        _to_epoch_ms(cycle_end),
        source_ids=source_ids,
    )
    models = aggregate_family_models(raw_rows, family, alias_lookup)
    return CycleModelUsageResponse(
        cycle_start=cycle_start.isoformat(),
        cycle_end=cycle_end.isoformat(),
        models=models,
    )


def cycle_model_usage_for_limits(
    conn: sqlite3.Connection,
    type_name: str,
    limits: Sequence[LimitResponse],
    alias_lookup: Mapping[str, str] | None,
    now: datetime,
    *,
    source_ids: Sequence[str] | None = None,
) -> list[CycleModelUsageResponse | None]:
    """Compute current-cycle per-model usage for each limit on a card (1-to-1 aligned)."""
    window_cache: dict[tuple[int, int], list[tuple[str, int]]] = {}
    results: list[CycleModelUsageResponse | None] = []
    for limit in limits:
        family = cycle_usage_family(type_name, limit)
        if family is None:
            results.append(None)
            continue
        window = cycle_window(limit, now)
        if window is None:
            results.append(None)
            continue
        cycle_start, cycle_end = window
        key = (_to_epoch_ms(cycle_start), _to_epoch_ms(cycle_end))
        if key not in window_cache:
            window_cache[key] = usage_store.query_model_usage_in_window(
                conn,
                key[0],
                key[1],
                source_ids=source_ids,
            )
        models = aggregate_family_models(window_cache[key], family, alias_lookup)
        results.append(
            CycleModelUsageResponse(
                cycle_start=cycle_start.isoformat(),
                cycle_end=cycle_end.isoformat(),
                models=models,
            )
        )
    return results
