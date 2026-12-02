"""Time-progress (pace) tick: which limits carry window_seconds.

Only Claude's 7-day window (not Fable), the GLM weekly token quota and the
Antigravity weekly windows get a window length; the dashboard draws the tick
on exactly those bars.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from ai_plan_insight.api_schemas import (
    AntigravityPushRequest,
    ClaudePushRequest,
    GrokPushRequest,
)
from ai_plan_insight.config import ProviderConfig
from ai_plan_insight.instance_config import V2Config
from ai_plan_insight.models import WEEK_SECONDS, LimitDetail, UsageInfo
from ai_plan_insight.provider_instances import V2RuntimeManager
from ai_plan_insight.provider_registry import convert_push_payload
from ai_plan_insight.providers.antigravity import AntigravityProvider
from ai_plan_insight.providers.bigmodel import BigModelProvider
from ai_plan_insight.providers.bigmodel_international import BigModelInternationalProvider


def test_week_is_seven_days():
    assert WEEK_SECONDS == 604800


def test_claude_tags_only_the_seven_day_window():
    payload = ClaudePushRequest(
        five_hour={"utilization": 0, "resets_at": "2026-12-02T18:19:59Z"},
        seven_day={"utilization": 11, "resets_at": "2026-12-06T12:00:00Z"},
        fable={"utilization": 0, "resets_at": "2026-12-06T12:00:00Z"},
    )
    resp = convert_push_payload("claude", "claude-team", "Claude 订阅 · Team", payload)
    assert [(l.time_unit, l.window_seconds) for l in resp.limits] == [
        ("小时", None),
        ("天", WEEK_SECONDS),
        ("天（Fable）", None),
    ]


def test_antigravity_push_tags_both_weekly_windows():
    payload = AntigravityPushRequest(windows=[
        {"group": "Claude", "window": "5h", "utilization": 0},
        {"group": "Claude", "window": "weekly", "utilization": 0},
        {"group": "Gemini", "window": "5h", "utilization": 16.42,
         "resets_at": "2026-12-02T17:05:38Z"},
        {"group": "Gemini", "window": "weekly", "utilization": 28.05,
         "resets_at": "2026-12-08T06:05:38Z"},
    ])
    resp = convert_push_payload("antigravity", "antigravity", "Antigravity · 主账号", payload)
    assert [(l.time_unit, l.window_seconds) for l in resp.limits] == [
        ("Claude 模型 · 5小时", None),
        ("Claude 模型 · 周", WEEK_SECONDS),
        ("Gemini 模型 · 5小时", None),
        ("Gemini 模型 · 周", WEEK_SECONDS),
    ]


def test_other_weekly_windows_stay_untagged_for_now():
    payload = GrokPushRequest(weekly={"utilization": 50, "resets_at": "2026-12-08T00:00:00Z"})
    resp = convert_push_payload("grok", "grok", "Grok 订阅 · x", payload)
    assert resp.limits[0].window_seconds is None


def test_antigravity_fetch_tags_weekly_groups():
    raw = {"accounts": [{
        "id": "a",
        "quota": {
            "subscription_tier": "ULTRA",
            "models": [
                {"name": "gemini-3-pro", "percentage": 84, "reset_time": "2026-12-02T17:05:38Z"},
            ],
            "quota_groups": [{
                "display_name": "Gemini Models",
                "buckets": [
                    {"window": "weekly", "remaining_fraction": 0.7195,
                     "reset_time": "2026-12-08T06:05:38Z"},
                ],
            }],
        },
    }]}
    provider = AntigravityProvider(ProviderConfig(api_key="k", base_url="http://x"))
    info = provider.parse_usage(raw)
    assert [(l.time_unit, l.window_seconds) for l in info.limits] == [
        ("Gemini 模型 · 5小时", None),
        ("Gemini 模型 · 周", WEEK_SECONDS),
    ]


def _ms(delta: timedelta) -> int:
    return int((datetime.now(timezone.utc) + delta).timestamp() * 1000)


@pytest.mark.parametrize("provider_cls", [BigModelProvider, BigModelInternationalProvider])
def test_glm_tags_only_the_weekly_token_quota(provider_cls):
    raw = {"data": {"level": "pro", "limits": [
        {"type": "TOKENS_LIMIT", "unit": 3, "number": 5, "percentage": 5,
         "nextResetTime": _ms(timedelta(minutes=30))},
        {"type": "TOKENS_LIMIT", "unit": 7, "number": 1, "percentage": 64,
         "nextResetTime": _ms(timedelta(days=1, hours=12))},
        {"type": "TIME_LIMIT", "unit": 5, "number": 1, "usage": 4000,
         "currentValue": 70, "remaining": 3930,
         "nextResetTime": _ms(timedelta(days=14))},
    ]}}
    info = provider_cls(ProviderConfig(api_key="k")).parse_usage(raw)
    assert [(l.time_unit, l.limit_type, l.window_seconds) for l in info.limits] == [
        ("hour", "TOKENS_LIMIT", None),
        ("week", "TOKENS_LIMIT", WEEK_SECONDS),
        ("month", "TIME_LIMIT", None),
    ]


def test_glm_weekly_reported_as_year_is_tagged_after_correction():
    raw = {"data": {"limits": [
        {"type": "TOKENS_LIMIT", "unit": 6, "number": 1, "percentage": 40,
         "nextResetTime": _ms(timedelta(days=3))},
    ]}}
    info = BigModelProvider(ProviderConfig(api_key="k")).parse_usage(raw)
    assert (info.limits[0].time_unit, info.limits[0].window_seconds) == ("week", WEEK_SECONDS)


def test_fetch_card_keeps_window_seconds(tmp_path: Path):
    cfg = V2Config.model_validate({"providers": {
        "glm": {"type": "bigmodel", "mode": "fetch", "label": "x", "api_key": "k"},
    }})
    mgr = V2RuntimeManager(cfg, tmp_path / "v2.db")
    reset = datetime(2026, 12, 4, 2, 0, tzinfo=timezone.utc)

    class FakeProvider:
        def authenticate(self):
            pass

        async def fetch_usage(self):
            return {}

        def parse_usage(self, raw):
            return UsageInfo(provider="GLM", raw_response={}, limits=[
                LimitDetail(duration=5, time_unit="hour", limit="100", used="5",
                            remaining="95", reset_time=reset),
                LimitDetail(duration=1, time_unit="week", limit="100", used="64",
                            remaining="36", reset_time=reset,
                            window_seconds=WEEK_SECONDS),
            ])

    with patch("ai_plan_insight.provider_instances.build_fetch_provider",
               return_value=FakeProvider()):
        resp = asyncio.run(mgr._fetch_one_instance("glm", cfg.providers["glm"]))
    assert [l.window_seconds for l in resp.limits] == [None, WEEK_SECONDS]
    # Survives the snapshot round trip (push cards are re-served from JSON).
    assert '"window_seconds":604800' in resp.model_dump_json()


INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"


def test_dashboard_draws_tick_only_for_tagged_limits():
    html = INDEX_HTML.read_text(encoding="utf-8")
    fn = html[html.index("function windowElapsedPercent(l)"):html.index("function renderPace(")]
    assert "if (!l.window_seconds || !l.reset_time) return null;" in fn
    # A snapshot older than its window says nothing about the new cycle.
    assert "if (left < 0 || left > windowMs) return null;" in fn
    start = html.index("  // Rate-limit card")
    card = html[start:html.index("  const subtitle = data.membership_level", start)]
    assert "const elapsed = pct !== null ? windowElapsedPercent(l) : null;" in card
    assert '<span class="bar-pace" style="left:${elapsed.toFixed(2)}%" aria-hidden="true"></span>' in card
    assert "renderPace(pct, elapsed)" in card


def test_pace_tick_overhangs_bar_and_is_cut_out_of_the_fill():
    html = INDEX_HTML.read_text(encoding="utf-8")
    css = html[html.index("  .bar-pace {"):html.index("  .limit-meta {")]
    # Outside .bar-bg, whose overflow:hidden would clip the overhang.
    assert ".bar-track { position: relative; }" in html
    assert "top: -3px;" in css and "bottom: -3px;" in css
    assert "background: var(--ink);" in css
    assert "box-shadow: 0 0 0 2px var(--surface-card);" in css


def test_pace_verdict_wording_and_colours():
    html = INDEX_HTML.read_text(encoding="utf-8")
    fn = html[html.index("function renderPace("):html.index("const BALANCE_LABELS")]
    assert "const PACE_EVEN_BAND = 3;" in html
    assert "verdict = `快 ${diff}%`; cls = ' is-fast';" in fn
    assert "verdict = `慢 ${-diff}%`; cls = ' is-slow';" in fn
    assert "let verdict = '持平';" in fn
    assert "时间 ${time}% · ${verdict}" in fn
    assert ".limit-pace.is-fast { color: var(--warning); }" in html
    assert ".limit-pace.is-slow { color: var(--success); }" in html
