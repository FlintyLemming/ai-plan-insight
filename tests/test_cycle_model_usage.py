"""Tests for current-cycle per-model token usage on weekly subscription bars."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from config_fixtures import seed_config

from ai_plan_insight import cycle_model_usage, provider_v2_store, usage_store
from ai_plan_insight.api_schemas import (
    AntigravityPushRequest,
    ClaudePushRequest,
    LimitResponse,
    UsageResponse,
)
from ai_plan_insight.instance_config import V2Config
from ai_plan_insight.models import WEEK_SECONDS
from ai_plan_insight.provider_instances import V2RuntimeManager
from ai_plan_insight.usage_store import UTC8

NOW = datetime.fromisoformat("2026-12-04T16:30:00+08:00")
CYCLE_END_STR = "2026-12-07T08:30:00Z"
CYCLE_END = datetime.fromisoformat("2026-12-07T08:30:00+00:00")
CYCLE_START = CYCLE_END - timedelta(seconds=WEEK_SECONDS)  # 2026-11-30T08:30:00+00:00


def _ms(dt: datetime) -> int:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = dt.astimezone(timezone.utc) - epoch
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _limit(**overrides) -> LimitResponse:
    base = dict(
        duration=7,
        time_unit="天",
        limit="100",
        used="40",
        remaining="60",
        reset_time=CYCLE_END_STR,
        window_seconds=WEEK_SECONDS,
    )
    base.update(overrides)
    return LimitResponse(**base)


def _ev(key: str, ts_ms: int, model_id: str, **overrides) -> dict:
    base = {
        "event_key": key,
        "ts_ms": ts_ms,
        "model_id": model_id,
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    }
    base.update(overrides)
    return base


@pytest.fixture
def db(tmp_path: Path):
    conn = sqlite3.connect(tmp_path / "usage.db")
    usage_store.init_schema(conn)
    provider_v2_store.init_v2_schema(conn)
    conn.commit()
    yield conn
    conn.close()


# ── Model family classification ───────────────────────────────


@pytest.mark.parametrize(
    "raw_model_id,expected",
    [
        # Claude variants
        ("claude-opus-4-6", "claude"),
        ("claude-sonnet-4-6", "claude"),
        ("claude-3-5-haiku-20241022", "claude"),
        ("anthropic/claude-3-5-sonnet-20241022", "claude"),
        ("us.anthropic.claude-sonnet-4-20250514-v1:0", "claude"),
        ("bedrock/anthropic.claude-3-7-sonnet-20250219-v1:0", "claude"),
        ("vertex_ai/claude-sonnet-4-5@20250929", "claude"),
        ("claude-opus-4-6:thinking", "claude"),
        ("cursor-claude-4-sonnet", "claude"),
        ("antigravity/claude-opus-4-6-thinking", "claude"),
        ("anthropic:claude-opus-4-6", "claude"),
        ("CLAUDE-OPUS-4-6", "claude"),
        ("  claude-sonnet-4  ", "claude"),
        ("claude3.5-sonnet", "claude"),
        # Gemini variants
        ("gemini-2.5-pro", "gemini"),
        ("gemini-2.5-flash", "gemini"),
        ("google/gemini-2.5-flash", "gemini"),
        ("vertex/gemini-3-pro-preview", "gemini"),
        ("models/gemini-2.5-pro", "gemini"),
        ("antigravity/gemini-3-pro-high", "gemini"),
        ("antigravity/gemini-2.5-pro:thinking", "gemini"),
        ("GEMINI-3-PRO-PREVIEW", "gemini"),
        ("gemini2.5-flash", "gemini"),
        # Non-matching models
        ("gpt-4o", None),
        ("gpt-5.3-codex", None),
        ("o3", None),
        ("deepseek-r1", None),
        ("glm-4.7", None),
        ("kimi-k2", None),
        ("qwen3", None),
        ("grok-4", None),
        ("mimo-v2-pro", None),
        ("", None),
        ("   ", None),
        # Vendor / client namespace without matching leaf
        ("openai/gpt-4o", None),
        ("anthropic/gpt-4o", None),
        ("claude-code/gpt-4o", None),
        ("gemini-cli/deepseek-r1", None),
        ("claude/", None),
        # Substring / word-boundary guards
        ("claudette-1", None),
        ("geminis-pro", None),
        ("gemma-2-27b", None),
        # Ambiguous both families
        ("claude-gemini-hybrid", None),
    ],
)
def test_classify_model_family(raw_model_id: str, expected: str | None):
    assert cycle_model_usage.classify_model_family(raw_model_id) == expected


# ── Provider & window eligibility ─────────────────────────────


@pytest.mark.parametrize(
    "type_name,overrides,expected",
    [
        ("claude", {"window_seconds": WEEK_SECONDS, "time_unit": "天"}, "claude"),
        ("claude", {"window_seconds": None, "duration": 5, "time_unit": "小时"}, None),
        ("claude", {"window_seconds": None, "duration": 7, "time_unit": "天（Fable）"}, None),
        ("claude", {"window_seconds": 5 * 3600, "duration": 5, "time_unit": "小时"}, None),
        (
            "antigravity",
            {"window_seconds": WEEK_SECONDS, "duration": 1, "time_unit": "Gemini 模型 · 周", "limit_type": "PERCENT"},
            "gemini",
        ),
        (
            "antigravity",
            {"window_seconds": WEEK_SECONDS, "duration": 1, "time_unit": "Claude 模型 · 周", "limit_type": "PERCENT"},
            None,
        ),
        (
            "antigravity",
            {"window_seconds": None, "duration": 1, "time_unit": "Gemini 模型 · 5小时", "limit_type": "PERCENT"},
            None,
        ),
        ("bigmodel", {"window_seconds": WEEK_SECONDS}, None),
        ("bigmodel_international", {"window_seconds": WEEK_SECONDS}, None),
        ("sub2api", {"window_seconds": WEEK_SECONDS, "time_unit": "周 (USD)"}, None),
        ("grok", {"window_seconds": WEEK_SECONDS}, None),
        ("cursor", {"window_seconds": WEEK_SECONDS}, None),
        ("qianwen", {"window_seconds": WEEK_SECONDS}, None),
        ("mimo_token_plan", {"window_seconds": WEEK_SECONDS}, None),
        ("kimi", {"window_seconds": WEEK_SECONDS}, None),
        ("codex", {"window_seconds": WEEK_SECONDS}, None),
    ],
)
def test_cycle_usage_family_eligibility(type_name: str, overrides: dict, expected: str | None):
    assert cycle_model_usage.cycle_usage_family(type_name, _limit(**overrides)) == expected


# ── Cycle window bounds & timezones ───────────────────────────


@pytest.mark.parametrize(
    "reset_time",
    [
        None,
        "",
        "   ",
        "not-a-timestamp",
        "2026-12-07",
        "2026-12-07T08:30:00",  # naive
    ],
)
def test_cycle_window_rejects_missing_invalid_or_naive_reset_time(reset_time):
    assert cycle_model_usage.cycle_window(_limit(reset_time=reset_time), NOW) is None


@pytest.mark.parametrize("window_seconds", [None, 0, -604800])
def test_cycle_window_rejects_non_positive_window_seconds(window_seconds):
    assert cycle_model_usage.cycle_window(_limit(window_seconds=window_seconds), NOW) is None


def test_cycle_window_active_boundaries_and_timezones():
    # Z suffix and non-UTC offsets parse cleanly
    lim_z = _limit(reset_time="2026-12-07T08:30:00Z")
    assert cycle_model_usage.cycle_window(lim_z, CYCLE_START) == (CYCLE_START, CYCLE_END)
    assert cycle_model_usage.cycle_window(lim_z, CYCLE_END) == (CYCLE_START, CYCLE_END)
    assert cycle_model_usage.cycle_window(lim_z, NOW) == (CYCLE_START, CYCLE_END)

    # Outside [cycle_start, cycle_end] -> None
    assert cycle_model_usage.cycle_window(lim_z, CYCLE_START - timedelta(microseconds=1)) is None
    assert cycle_model_usage.cycle_window(lim_z, CYCLE_END + timedelta(microseconds=1)) is None

    # UTC+8 reset_time compared against UTC now
    lim_utc8 = _limit(reset_time="2026-12-07T16:30:00+08:00")
    start, end = cycle_model_usage.cycle_window(lim_utc8, NOW.astimezone(timezone.utc))
    assert start.isoformat() == "2026-11-30T16:30:00+08:00"
    assert end.isoformat() == "2026-12-07T16:30:00+08:00"

    # Negative UTC offset
    lim_est = _limit(reset_time="2026-12-07T03:30:00-05:00")
    start_est, end_est = cycle_model_usage.cycle_window(lim_est, NOW)
    assert start_est == CYCLE_START
    assert end_est == CYCLE_END


# ── Store window query & index coverage ───────────────────────


def test_query_model_usage_in_window_bounds_5_categories_and_ts_zero(db):
    start_ms = _ms(CYCLE_START)
    end_ms = _ms(CYCLE_END)

    events = [
        # Just before start -> excluded
        _ev("before", start_ms - 1, "claude-opus-4-6", input_tokens=999, output_tokens=0),
        # Exact start -> included (tests all 5 token categories)
        _ev(
            "at-start",
            start_ms,
            "claude-opus-4-6",
            input_tokens=10,
            output_tokens=20,
            cache_read_tokens=30,
            cache_write_tokens=40,
            reasoning_tokens=50,
        ),
        # Just before end -> included
        _ev("before-end", end_ms - 1, "claude-opus-4-6", input_tokens=5, output_tokens=0),
        # Exact end -> excluded (half-open [start, end))
        _ev("at-end", end_ms, "claude-opus-4-6", input_tokens=888, output_tokens=0),
        # ts_ms == 0 inside cycle calendar date -> excluded
        _ev("no-ts", 0, "claude-opus-4-6", date="2026-12-04", input_tokens=777, output_tokens=0),
        # Zero-token row -> excluded
        _ev("zero", start_ms + 1000, "claude-sonnet-4-6", input_tokens=0, output_tokens=0),
    ]
    usage_store.upsert_events(db, "m1", events)
    db.commit()

    rows = usage_store.query_model_usage_in_window(db, start_ms, end_ms)
    assert rows == [("claude-opus-4-6", 155)]

    # Even if caller passes start_ms=0 directly, ts_ms == 0 rows remain excluded
    rows_from_zero = usage_store.query_model_usage_in_window(db, 0, end_ms)
    assert ("claude-opus-4-6", 155 + 999) in rows_from_zero
    assert all(total != 155 + 999 + 777 for _, total in rows_from_zero)

    # Inverted or empty range returns []
    assert usage_store.query_model_usage_in_window(db, end_ms, start_ms) == []
    assert usage_store.query_model_usage_in_window(db, start_ms, start_ms) == []


def test_query_model_usage_in_window_uses_covering_index(db):
    plan = db.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT model_id, "
        "COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) "
        "+ COALESCE(SUM(cache_read_tokens), 0) + COALESCE(SUM(cache_write_tokens), 0) "
        "+ COALESCE(SUM(reasoning_tokens), 0) AS total "
        "FROM usage_event "
        "WHERE date BETWEEN ? AND ? AND ts_ms >= ? AND ts_ms < ? "
        "GROUP BY model_id HAVING total > 0 "
        "ORDER BY total DESC, model_id",
        ("2026-11-29", "2026-12-08", _ms(CYCLE_START), _ms(CYCLE_END)),
    ).fetchall()
    details = " ".join(str(r[3]) for r in plan)
    assert "COVERING INDEX idx_usage_event_date_hourly" in details


def test_query_model_usage_in_window_cross_midnight_utc_utc8_boundary(db):
    # Reset at 2026-12-07T16:00:00Z = 2026-12-08T00:00:00+08:00 (exact UTC+8 midnight).
    end_dt = datetime.fromisoformat("2026-12-07T16:00:00+00:00")
    start_dt = end_dt - timedelta(seconds=WEEK_SECONDS)  # 2026-12-01T00:00:00+08:00
    start_ms, end_ms = _ms(start_dt), _ms(end_dt)

    usage_store.upsert_events(
        db,
        "m1",
        [
            _ev("e-pre", start_ms - 1, "gemini-2.5-pro", input_tokens=500, output_tokens=0),
            _ev("e-start", start_ms, "gemini-2.5-pro", input_tokens=100, output_tokens=0),
            _ev("e-end-1", end_ms - 1, "gemini-2.5-pro", input_tokens=200, output_tokens=0),
            _ev("e-end", end_ms, "gemini-2.5-pro", input_tokens=600, output_tokens=0),
        ],
    )
    db.commit()

    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms) == [
        ("gemini-2.5-pro", 300),
    ]


def test_source_ids_filter_none_empty_subset_and_hidden_consistency(db):
    ts = _ms(NOW)
    usage_store.upsert_events(db, "m1", [_ev("k1", ts, "claude-opus-4-6", input_tokens=100, output_tokens=0)])
    usage_store.upsert_events(db, "m2", [_ev("k2", ts, "claude-opus-4-6", input_tokens=200, output_tokens=0)])
    usage_store.upsert_events(db, "m3", [_ev("k3", ts, "claude-sonnet-4-6", input_tokens=300, output_tokens=0)])
    # Mark m2 hidden: consistent with the Usage tab, historical events remain included.
    usage_store.hide_source(db, "m2", NOW.isoformat())
    db.commit()

    start_ms, end_ms = _ms(CYCLE_START), _ms(CYCLE_END)
    # None -> all sources (including hidden m2)
    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids=None) == [
        ("claude-opus-4-6", 300),
        ("claude-sonnet-4-6", 300),
    ]
    # Empty list / tuple -> [] without invalid IN () SQL
    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids=[]) == []
    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids=()) == []
    # Subset
    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids=["m1"]) == [
        ("claude-opus-4-6", 100),
    ]
    assert usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids=("m1", "m3")) == [
        ("claude-sonnet-4-6", 300),
        ("claude-opus-4-6", 100),
    ]
    # Bare string is rejected rather than iterating characters
    with pytest.raises(TypeError):
        usage_store.query_model_usage_in_window(db, start_ms, end_ms, source_ids="m1")

    # Also verify source_ids pass-through on cycle_model_usage_for_limit
    lim = _limit()
    res_empty = cycle_model_usage.cycle_model_usage_for_limit(
        db, "claude", lim, {}, NOW, source_ids=[],
    )
    assert res_empty is not None
    assert res_empty.models == []

    res_m1 = cycle_model_usage.cycle_model_usage_for_limit(
        db, "claude", lim, {}, NOW, source_ids=["m1"],
    )
    assert res_m1 is not None
    assert [(m.model, m.total_tokens) for m in res_m1.models] == [("claude-opus-4-6", 100)]


# ── Alias merging, family filtering, and sorting ──────────────


def test_alias_merging_before_family_lookup_and_sorting(db):
    ts = _ms(NOW)
    usage_store.upsert_events(
        db,
        "m1",
        [
            # Two raw Claude IDs aliased to a label WITHOUT the word "claude"
            _ev("c1", ts, "anthropic/claude-opus-4-6", input_tokens=1_000, output_tokens=500, cache_read_tokens=200),
            _ev("c2", ts, "us.anthropic.claude-opus-4-6-v1:0", input_tokens=300, output_tokens=0),
            # Another Claude model with tie-breaking total
            _ev("c3", ts, "claude-sonnet-4-6", input_tokens=500, output_tokens=0),
            _ev("c4", ts, "claude-haiku-4-5", input_tokens=500, output_tokens=0),
            # Non-Claude model aliased to a label WITH the word "Claude" -> MUST NOT be included
            _ev("g1", ts, "gpt-4o", input_tokens=9_999, output_tokens=0),
            # Gemini models (two raw IDs aliased to a label without "gemini")
            _ev("gm1", ts, "google/gemini-2.5-pro", input_tokens=4_000, output_tokens=1_000, reasoning_tokens=500),
            _ev("gm2", ts, "models/gemini-2.5-pro", input_tokens=500, output_tokens=0),
            _ev("gm3", ts, "antigravity/gemini-3-flash", input_tokens=2_000, output_tokens=0),
        ],
    )
    db.commit()

    alias_lookup = {
        "anthropic/claude-opus-4-6": "Opus 4.6",
        "us.anthropic.claude-opus-4-6-v1:0": "Opus 4.6",
        "gpt-4o": "Claude Impostor",
        "google/gemini-2.5-pro": "Pro 2.5",
        "models/gemini-2.5-pro": "Pro 2.5",
    }

    claude_res = cycle_model_usage.cycle_model_usage_for_limit(
        db, "claude", _limit(), alias_lookup, NOW,
    )
    assert claude_res is not None
    assert claude_res.cycle_start == "2026-11-30T08:30:00+00:00"
    assert claude_res.cycle_end == "2026-12-07T08:30:00+00:00"
    assert [(m.model, m.total_tokens) for m in claude_res.models] == [
        ("Opus 4.6", 2_000),
        # Equal totals sorted alphabetically by canonical model name
        ("claude-haiku-4-5", 500),
        ("claude-sonnet-4-6", 500),
    ]

    gemini_limit = _limit(duration=1, time_unit="Gemini 模型 · 周", limit_type="PERCENT")
    gemini_res = cycle_model_usage.cycle_model_usage_for_limit(
        db, "antigravity", gemini_limit, alias_lookup, NOW,
    )
    assert gemini_res is not None
    assert [(m.model, m.total_tokens) for m in gemini_res.models] == [
        ("Pro 2.5", 6_000),
        ("antigravity/gemini-3-flash", 2_000),
    ]


# ── V2RuntimeManager.get_usage_v2() & graceful fallback ───────


def test_runtime_manager_attaches_cycle_model_usage_and_preserves_snapshot(tmp_path: Path):
    db_path = tmp_path / "runtime.db"
    with sqlite3.connect(db_path) as conn:
        usage_store.init_schema(conn)
        provider_v2_store.init_v2_schema(conn)
        ts = _ms(NOW)
        usage_store.upsert_events(
            conn,
            "laptop",
            [
                _ev("c1", ts, "claude-opus-4-6", input_tokens=10_000_000, output_tokens=8_420_000),
                _ev("c2", ts, "anthropic/claude-sonnet-4-6", input_tokens=6_150_000, output_tokens=0),
                _ev("g1", ts, "antigravity/gemini-3-pro-high", input_tokens=12_340_000, output_tokens=0),
                _ev("o1", ts, "gpt-5.3-codex", input_tokens=50_000_000, output_tokens=0),
            ],
        )
        conn.commit()

    config = V2Config.model_validate(
        {
            "providers": {
                "claude-main": {"type": "claude", "mode": "push", "label": "主力", "order": 1},
                "ag-main": {"type": "antigravity", "mode": "push", "label": "Ultra", "order": 2},
                "claude-err": {"type": "claude", "mode": "push", "label": "报错", "order": 3},
                "grok-main": {"type": "grok", "mode": "push", "label": "Grok", "order": 4},
            },
            "model_aliases": {
                "claude-sonnet-4-6": ["anthropic/claude-sonnet-4-6"],
                "Gemini 3 Pro": ["antigravity/gemini-3-pro-high"],
            },
        }
    )
    mgr = V2RuntimeManager(config, db_path)

    asyncio.run(
        mgr.handle_push(
            "claude-main",
            ClaudePushRequest(
                five_hour={"utilization": 15, "resets_at": "2026-12-04T19:00:00+08:00"},
                seven_day={"utilization": 62, "resets_at": CYCLE_END_STR},
                fable={"utilization": 5, "resets_at": CYCLE_END_STR},
            ),
        )
    )
    asyncio.run(
        mgr.handle_push(
            "ag-main",
            AntigravityPushRequest(
                plan="Google AI Ultra",
                windows=[
                    {"group": "Gemini", "window": "5h", "utilization": 10, "resets_at": "2026-12-04T20:00:00+08:00"},
                    {"group": "Gemini", "window": "weekly", "utilization": 40, "resets_at": CYCLE_END_STR},
                    {"group": "Claude", "window": "weekly", "utilization": 25, "resets_at": CYCLE_END_STR},
                ],
            ),
        )
    )
    # Simulate an error card that somehow still carries a weekly limit in memory
    mgr._pushed_results["claude-err"] = UsageResponse(
        provider="Claude 订阅 · 报错",
        limits=[_limit()],
        error="需要重新登录",
    )
    mgr._pushed_at["claude-err"] = NOW
    # Non-eligible provider card
    mgr._pushed_results["grok-main"] = UsageResponse(
        provider="Grok · Grok",
        limits=[_limit()],
    )
    mgr._pushed_at["grok-main"] = NOW
    mgr._pushed_at["claude-main"] = NOW
    mgr._pushed_at["ag-main"] = NOW

    with patch("ai_plan_insight.provider_instances.datetime") as clock:
        clock.now.return_value = NOW
        cards = {c["instance_id"]: c for c in mgr.get_usage_v2()}

    # Claude main: 5h -> None, 7d -> Claude models, Fable -> None
    c_limits = cards["claude-main"]["limits"]
    assert c_limits[0]["cycle_model_usage"] is None
    assert c_limits[2]["cycle_model_usage"] is None
    assert c_limits[1]["cycle_model_usage"] == {
        "cycle_start": "2026-11-30T08:30:00+00:00",
        "cycle_end": "2026-12-07T08:30:00+00:00",
        "models": [
            {"model": "claude-opus-4-6", "total_tokens": 18_420_000},
            {"model": "claude-sonnet-4-6", "total_tokens": 6_150_000},
        ],
    }

    # Antigravity main: Gemini 5h -> None, Gemini weekly -> Gemini models, Claude weekly -> None
    ag_limits = cards["ag-main"]["limits"]
    assert ag_limits[0]["cycle_model_usage"] is None
    assert ag_limits[2]["cycle_model_usage"] is None
    assert ag_limits[1]["cycle_model_usage"] == {
        "cycle_start": "2026-11-30T08:30:00+00:00",
        "cycle_end": "2026-12-07T08:30:00+00:00",
        "models": [
            {"model": "Gemini 3 Pro", "total_tokens": 12_340_000},
        ],
    }

    # Error card & non-eligible provider -> None
    assert cards["claude-err"]["limits"][0]["cycle_model_usage"] is None
    assert cards["grok-main"]["limits"][0]["cycle_model_usage"] is None

    # In-memory cached UsageResponse objects were NOT mutated
    assert mgr._pushed_results["claude-main"].limits[1].cycle_model_usage is None
    assert mgr._pushed_results["ag-main"].limits[1].cycle_model_usage is None


def test_runtime_manager_gracefully_handles_missing_usage_event_table(tmp_path: Path, caplog):
    # Temp DB with provider_v2 tables ONLY (no usage_event table)
    db_path = tmp_path / "no_events.db"
    with sqlite3.connect(db_path) as conn:
        provider_v2_store.init_v2_schema(conn)
        conn.commit()

    config = V2Config.model_validate(
        {"providers": {"claude": {"type": "claude", "mode": "push", "label": "test"}}}
    )
    mgr = V2RuntimeManager(config, db_path)
    asyncio.run(
        mgr.handle_push(
            "claude",
            ClaudePushRequest(seven_day={"utilization": 50, "resets_at": CYCLE_END_STR}),
        )
    )
    mgr._pushed_at["claude"] = NOW

    with caplog.at_level(logging.WARNING, logger="ai_plan_insight.provider_instances"):
        with patch("ai_plan_insight.provider_instances.datetime") as clock:
            clock.now.return_value = NOW
            cards = mgr.get_usage_v2()

    assert len(cards) == 1
    assert cards[0]["limits"][0]["cycle_model_usage"] is None
    assert cards[0]["limits"][0]["daily_usage"] is not None
    assert any("cycle model usage read failed" in rec.message for rec in caplog.records)


def test_runtime_manager_returns_none_when_reset_outside_cycle_and_empty_list_when_no_events(
    tmp_path: Path,
):
    db_path = tmp_path / "empty_events.db"
    with sqlite3.connect(db_path) as conn:
        usage_store.init_schema(conn)
        provider_v2_store.init_v2_schema(conn)
        conn.commit()

    config = V2Config.model_validate(
        {
            "providers": {
                "claude-active": {"type": "claude", "mode": "push", "label": "active", "order": 1},
                "claude-expired": {"type": "claude", "mode": "push", "label": "expired", "order": 2},
            }
        }
    )
    mgr = V2RuntimeManager(config, db_path)
    asyncio.run(
        mgr.handle_push(
            "claude-active",
            ClaudePushRequest(seven_day={"utilization": 20, "resets_at": CYCLE_END_STR}),
        )
    )
    asyncio.run(
        mgr.handle_push(
            "claude-expired",
            ClaudePushRequest(seven_day={"utilization": 20, "resets_at": "2026-12-01T00:00:00Z"}),
        )
    )
    mgr._pushed_at["claude-active"] = NOW
    mgr._pushed_at["claude-expired"] = NOW

    with patch("ai_plan_insight.provider_instances.datetime") as clock:
        clock.now.return_value = NOW
        cards = {c["instance_id"]: c for c in mgr.get_usage_v2()}

    assert cards["claude-active"]["limits"][0]["cycle_model_usage"] == {
        "cycle_start": "2026-11-30T08:30:00+00:00",
        "cycle_end": "2026-12-07T08:30:00+00:00",
        "models": [],
    }
    assert cards["claude-expired"]["limits"][0]["cycle_model_usage"] is None


# ── FastAPI GET /api/usage/v2 integration ─────────────────────


def test_api_usage_v2_end_to_end(tmp_path: Path):
    import ai_plan_insight.web as web_mod

    db_path = seed_config(
        tmp_path / "usage.db",
        providers={
            "claude-work": {"type": "claude", "mode": "push", "label": "工作号", "order": 1},
            "ag-ultra": {"type": "antigravity", "mode": "push", "label": "Ultra", "order": 2},
        },
        model_aliases={
            "Opus Main": ["claude-opus-4-6", "us.anthropic.claude-opus-4-6-v1:0"],
            "Gemini Pro": ["google/gemini-2.5-pro"],
        },
        push_auth_secret="secret-123",
        enforce_push_auth=True,
    )
    web_mod._config_path = str(tmp_path / "config.json")
    web_mod._usage_db_path = db_path
    web_mod._v2_manager = None
    web_mod._config_service = None

    now = datetime.now(timezone.utc).replace(microsecond=0)
    reset_dt = now + timedelta(days=3)
    start_dt = reset_dt - timedelta(seconds=WEEK_SECONDS)
    in_cycle_ms = _ms(now - timedelta(hours=2))
    out_cycle_ms = _ms(start_dt - timedelta(hours=1))
    headers = {"Authorization": "Bearer secret-123"}

    try:
        with TestClient(web_mod.app) as client:
            # Ingest usage events across two machines
            r1 = client.post(
                "/api/usage/events",
                json={
                    "source_id": "macbook",
                    "events": [
                        _ev(
                            "e1",
                            in_cycle_ms,
                            "claude-opus-4-6",
                            input_tokens=1_000_000,
                            output_tokens=200_000,
                            cache_read_tokens=500_000,
                            cache_write_tokens=100_000,
                            reasoning_tokens=50_000,
                        ),
                        _ev("e2", in_cycle_ms, "google/gemini-2.5-pro", input_tokens=3_000_000, output_tokens=500_000),
                        _ev("e3", out_cycle_ms, "claude-opus-4-6", input_tokens=9_999_999, output_tokens=0),
                        _ev(
                            "e4",
                            0,
                            "claude-opus-4-6",
                            date=now.astimezone(UTC8).date().isoformat(),
                            input_tokens=8_888_888,
                            output_tokens=0,
                        ),
                        _ev("e5", in_cycle_ms, "gpt-5.3-codex", input_tokens=4_000_000, output_tokens=0),
                    ],
                },
                headers=headers,
            )
            assert r1.status_code == 200

            r2 = client.post(
                "/api/usage/events",
                json={
                    "source_id": "desktop",
                    "events": [
                        _ev("e6", in_cycle_ms, "us.anthropic.claude-opus-4-6-v1:0", input_tokens=150_000, output_tokens=0),
                        _ev("e7", in_cycle_ms, "claude-sonnet-4-6", input_tokens=400_000, output_tokens=100_000),
                        _ev("e8", in_cycle_ms, "gemini-2.5-flash", input_tokens=250_000, output_tokens=50_000),
                    ],
                },
                headers=headers,
            )
            assert r2.status_code == 200

            # Push Claude & Antigravity cards
            assert (
                client.post(
                    "/api/push/v2/claude-work",
                    json={
                        "five_hour": {"utilization": 12, "resets_at": (now + timedelta(hours=3)).isoformat()},
                        "seven_day": {"utilization": 55, "resets_at": reset_dt.isoformat()},
                        "fable": {"utilization": 8, "resets_at": reset_dt.isoformat()},
                    },
                    headers=headers,
                ).status_code
                == 200
            )
            assert (
                client.post(
                    "/api/push/v2/ag-ultra",
                    json={
                        "plan": "Google AI Ultra",
                        "windows": [
                            {"group": "Gemini", "window": "5h", "utilization": 10, "resets_at": (now + timedelta(hours=2)).isoformat()},
                            {"group": "Gemini", "window": "weekly", "utilization": 30, "resets_at": reset_dt.isoformat()},
                            {"group": "Claude", "window": "weekly", "utilization": 20, "resets_at": reset_dt.isoformat()},
                        ],
                    },
                    headers=headers,
                ).status_code
                == 200
            )

            resp = client.get("/api/usage/v2")
            assert resp.status_code == 200
            cards = {c["instance_id"]: c for c in resp.json()}

            claude_limits = cards["claude-work"]["limits"]
            assert claude_limits[0]["cycle_model_usage"] is None
            assert claude_limits[2]["cycle_model_usage"] is None
            assert claude_limits[1]["cycle_model_usage"] == {
                "cycle_start": start_dt.isoformat(),
                "cycle_end": reset_dt.isoformat(),
                "models": [
                    {"model": "Opus Main", "total_tokens": 2_000_000},
                    {"model": "claude-sonnet-4-6", "total_tokens": 500_000},
                ],
            }

            ag_limits = cards["ag-ultra"]["limits"]
            assert ag_limits[0]["cycle_model_usage"] is None
            assert ag_limits[2]["cycle_model_usage"] is None
            assert ag_limits[1]["cycle_model_usage"] == {
                "cycle_start": start_dt.isoformat(),
                "cycle_end": reset_dt.isoformat(),
                "models": [
                    {"model": "Gemini Pro", "total_tokens": 3_500_000},
                    {"model": "gemini-2.5-flash", "total_tokens": 300_000},
                ],
            }
    finally:
        web_mod._v2_manager = None
        web_mod._config_service = None
