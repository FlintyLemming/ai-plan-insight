"""Execute the real dashboard JS without a server; backend contract is fixture-only."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")

# Minimal DOM for bootstrapping the complete script. Layout/touch rendering is
# covered by browser fixture testing.
RUNNER = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, hidden: true, style: {}, dataset: {}, attributes: {}, listeners: {},
    isConnected: true, offsetWidth: 300, offsetHeight: 420,
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    querySelectorAll() { return []; },
    querySelector() { return element('close'); },
    closest() { return null; },
    focus() { this.focused = true; },
    getBoundingClientRect() { return { right: 350, top: 240, bottom: 264 }; },
  });
  return elements.get(id);
}
class FixedDate extends Date {
  constructor(...args) { super(...(args.length ? args : ['2026-12-04T08:30:00Z'])); }
  static now() { return Date.parse('2026-12-04T08:30:00Z'); }
}
const document = element('document');
document.getElementById = element;
document.visibilityState = 'visible';
const window = element('window');
window.innerWidth = 390;
window.innerHeight = 844;
const context = vm.createContext({
  document, window, Date: FixedDate, Intl, URLSearchParams,
  location: { search: '', pathname: '/' }, history: { replaceState() {} },
  localStorage: { getItem() { return null; }, setItem() {} },
  setInterval() { return 1; }, clearInterval() {}, setTimeout() {}, clearTimeout() {},
  fetch() { return new Promise(() => {}); },
  fixture: input.fixture, element,
});
vm.runInContext(input.script, context);
const result = vm.runInContext(input.expression, context);
process.stdout.write(JSON.stringify(result));
"""


@pytest.fixture(scope="module")
def js():
    source = INDEX_HTML.read_text(encoding="utf-8")
    script = re.findall(r"<script>([\s\S]*?)</script>", source)[-1]

    def run(expression, fixture=None):
        result = subprocess.run(
            [NODE, "-e", RUNNER],
            input=json.dumps({"script": script, "expression": expression, "fixture": fixture}),
            capture_output=True, text=True, check=True, timeout=15,
            # In particular, do not accidentally pass because local time = Beijing.
            env={**os.environ, "TZ": "America/Los_Angeles"},
        )
        return json.loads(result.stdout)

    return run


def daily(**overrides):
    return {
        "date": "2026-12-04", "status": "ok", "percent": 16, "used": 32,
        "segment_percent": 16, "baseline_at": "2026-12-03T16:00:00Z",
        "updated_at": "2026-12-04T08:30:00Z", "reason": None,
        "estimated": False, "reset": False, **overrides,
    }


def limit(**overrides):
    return {
        "duration": 7, "time_unit": "7 天", "limit_type": "PERCENT",
        "used": "62", "limit": "100", "usage_details": [],
        "reset_time": "2026-12-07T08:30:00Z", "window_seconds": 604800,
        **overrides,
    }


def card(limits, **overrides):
    return {
        "type": "claude", "provider": "Claude", "limits": limits,
        "balances": {}, "model_stats": [], **overrides,
    }


def stripe_width(rendered):
    match = re.search(r'class="daily-quota-segment[^\"]*" style="width:([^%]+)%', rendered)
    return float(match[1]) if match else None


@pytest.mark.parametrize("state, label", [
    ({}, "今日 16%"),
    ({"estimated": True}, "今日 ≈ 16%"),
    ({"status": "partial", "percent": 8.123}, "今日 ≥ 8.12%"),
    ({"status": "unavailable", "percent": None}, "今日 —"),
    ({"status": "ok", "percent": None}, "今日 —"),
    ({"status": "ok", "percent": -1}, "今日 —"),
    ({"percent": 0}, "今日 0%"),
    ({"percent": 0.004}, "今日 <0.01%"),
    ({"status": "partial", "percent": 0.004}, "今日 > 0%"),
    ({"percent": 125.345}, "今日 125.34%"),
    ({"date": "2026-12-03"}, "12-03 16%"),
    ({"date": "2026-12-03", "status": "partial"}, "12-03 ≥ 16%"),
])
def test_daily_labels(js, state, label):
    assert js("dailyQuotaLabel(fixture)", daily(**state)) == label


def test_only_backend_tagged_limits_opt_in(js):
    limits = [
        limit(time_unit="5 小时", duration=5, window_seconds=None),
        limit(daily_usage=daily()),
        limit(time_unit="7 天（Fable）", window_seconds=None, daily_usage=None),
    ]
    rendered = js("renderCard(fixture)", card(limits))
    assert rendered.count('class="daily-quota-today') == 1
    assert rendered.count('class="daily-quota-segment') == 1
    assert rendered.count('class="bar-pace"') == 1
    assert "7 天（Fable）" in rendered
    assert "limit-pace" not in rendered
    for l in [limits[0], limits[2], limit(daily_usage=None)]:
        rendered = js("renderCard(fixture)", card([l]))
        assert "daily-quota" not in rendered
        assert "62.00%" in rendered


@pytest.mark.parametrize("pct, color", [(0, "low"), (59.99, "low"), (60, "mid"), (84.99, "mid"), (85, "high"), (130, "high")])
def test_severity_thresholds_and_cumulative_percentage(js, pct, color):
    rendered = js("renderCard(fixture)", card([limit(used=str(pct), daily_usage=daily())]))
    assert f'daily-quota-fill {color}' in rendered
    assert f'style="width:{min(pct, 100)}%"' in rendered
    assert f"累计 {pct}%" in rendered


@pytest.mark.parametrize("used, percent, segment, expected", [
    (62, 16, 16, 16 / 62 * 100),
    (9, 17, 4, 4 / 9 * 100),  # reset: do not use the daily total or all of this cycle
    (9, 117, 20, 100),         # clamp to the visible fill
    (140, 180, 30, None),
    (140, 180, 120, 80),
    (0.003, 0.001, 0.001, 100 / 3),
    (62, 0.0001, 0.0001, 0.0001 / 62 * 100),
    (0, 17, 4, None),
    (62, 0, 0, None),
    (62, 16, None, None),
    (62, 16, -2, None),
])
def test_stripe_is_only_current_cycle_true_scale(js, used, percent, segment, expected):
    rendered = js("renderCard(fixture)", card([limit(
        used=str(used), daily_usage=daily(percent=percent, segment_percent=segment, reset=True),
    )]))
    width = stripe_width(rendered)
    if expected is None:
        assert width is None
    else:
        assert width == pytest.approx(expected)
    if 0 < used < 0.01:
        assert f'style="width:{used}%"' in rendered
        assert "累计 &lt;0.01%" in rendered


@pytest.mark.parametrize("state", [
    {"reason": "stale"},
    {"reset": True, "reason": "reset"},
    {"status": "partial", "reason": "missing_baseline"},
])
def test_no_caption_rows_under_the_bar(js, state):
    rendered = js("renderCard(fixture)", card([limit(daily_usage=daily(**state))]))
    assert "daily-quota-note" not in rendered
    for gone in ("斜纹", "周重置", "已观测", "基线", "数据截至"):
        assert gone not in rendered


def test_unavailable_never_paints_a_stripe_even_with_numbers(js):
    rendered = js("renderCard(fixture)", card([limit(daily_usage=daily(status="unavailable"))]))
    assert stripe_width(rendered) is None
    assert '<span class="daily-quota-today unknown">今日 —</span>' in rendered


def test_count_based_quota_does_not_truncate_fractional_usage(js):
    rendered = js("renderCard(fixture)", card([limit(
        limit_type="TOKENS_LIMIT", time_unit="week", duration=1,
        used="0.006", limit="200", daily_usage=daily(percent=0.002, segment_percent=0.002),
    )]))
    assert 'style="width:0.003%"' in rendered
    assert "1 周" in rendered
    assert stripe_width(rendered) == pytest.approx(200 / 3)


def test_beijing_date_does_not_follow_browser_timezone(js):
    assert js("beijingDate(new Date('2026-12-03T17:00:00Z'))") == "2026-12-04"


def test_nonfinite_percentages_and_segments_are_not_rendered(js):
    assert js("[NaN, Infinity, -Infinity].map(formatQuotaPercent)") == ["—"] * 3
    rendered = js("renderCard({...fixture, limits: fixture.limits.map(l => ({...l, daily_usage: {...l.daily_usage, segment_percent: Infinity}}))})",
                  card([limit(daily_usage=daily())]))
    assert stripe_width(rendered) is None
    assert "Infinity" not in rendered


def test_today_is_plain_text_and_escapes_api_text(js):
    rendered = js("renderCard(fixture)", card([limit(
        time_unit='7 天 <img src=x onerror="alert(1)">',
        daily_usage=daily(),
    )]))
    assert '<img' not in rendered
    assert '<span class="daily-quota-today">今日 16%</span>' in rendered
    for gone in ("<button", "title=", "aria-haspopup", "daily-quota-popover", "用量说明"):
        assert gone not in rendered


def weekly_usd(**overrides):
    return limit(
        time_unit="周 (USD)", limit_type="TOKENS_LIMIT", limit="200", used="116",
        reset_time=None, window_seconds=None, daily_usage=daily(percent=6.4, used=12.8, segment_percent=6.4),
        **overrides,
    )


@pytest.mark.parametrize("weekly_first", [False, True])
def test_sub2api_selects_weekly_usd_keeps_other_primary_and_rows(js, weekly_first):
    weekly = weekly_usd()
    monthly = limit(time_unit="月 (USD)", duration=30, used="150", limit="500", limit_type="TOKENS_LIMIT")
    limits = [weekly, monthly] if weekly_first else [monthly, weekly]
    rendered = js("renderCard(fixture)", card(limits, type="sub2api", balances={"钱包余额": "$99"}, model_stats=[
        {"model": "test-model", "requests": 3, "total_tokens": 1000},
    ]))
    assert rendered.count('class="daily-quota-today') == 1
    assert ">周额度</span>" in rendered
    assert "今日 6.4%" in rendered
    assert "钱包余额" in rendered and "$99" in rendered
    assert "test-model" in rendered and "3 次" in rendered
    assert "bar-pace" not in rendered
    assert 'class="limit-meta daily-quota-amount">$116.00 / $200.00' in rendered
    assert ("余额使用 ($150.00 / $500.00)" in rendered) is not weekly_first
    assert "余额使用 ($116.00 / $200.00)" not in rendered


def test_sub2api_weekly_without_model_stats_still_renders(js):
    data = card([weekly_usd()], type="sub2api")
    del data["model_stats"]
    rendered = js("renderCard(fixture)", data)
    assert ">周额度</span>" in rendered
    assert "余额使用" not in rendered


@pytest.mark.parametrize("kind", ["sub2api", "codex"])
def test_untagged_usd_provider_layout_unchanged(js, kind):
    weekly = weekly_usd()
    weekly["daily_usage"] = None
    rendered = js("renderCard(fixture)", card([weekly], type=kind))
    assert "daily-quota" not in rendered
    assert "余额使用 ($116.00 / $200.00)" in rendered
    assert "58.0%" in rendered


def test_sub2api_wallet_only_unchanged(js):
    rendered = js("renderCard(fixture)", card([], type="sub2api", balances={"钱包余额": "$99"}))
    assert "daily-quota" not in rendered
    assert "bar-fill" not in rendered
    assert "$99" in rendered


def test_preserves_six_pixel_theme_bar_and_no_minimum_stripe_width():
    source = INDEX_HTML.read_text(encoding="utf-8")
    bar = source.split("  .bar-bg {", 1)[1].split("}", 1)[0]
    stripe = source.split("  .daily-quota-segment {", 1)[1].split("}", 1)[0]
    assert "height: 6px" in bar
    assert "min-width" not in stripe
    assert "right: 0" in stripe
    assert "repeating-linear-gradient" in stripe
    assert "--balance-card-width: 364px" in source
    assert "limit-pace" not in source
    assert "daily-quota-popover" not in source
