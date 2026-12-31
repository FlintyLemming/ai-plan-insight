"""Execute the real dashboard JS to test per-model current-cycle usage rendering."""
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


def cycle_usage(models, **overrides):
    return {
        "cycle_start": "2026-11-30T08:30:00+00:00",
        "cycle_end": "2026-12-07T08:30:00+00:00",
        "models": models,
        **overrides,
    }


def limit(**overrides):
    return {
        "duration": 7, "time_unit": "天", "limit_type": "TOKENS_LIMIT",
        "used": "62", "limit": "100", "usage_details": [],
        "reset_time": "2026-12-07T08:30:00Z", "window_seconds": 604800,
        **overrides,
    }


def card(limits, **overrides):
    return {
        "type": "claude", "provider": "Claude", "limits": limits,
        "balances": {}, "model_stats": [], **overrides,
    }


def extract_cycle_rows(rendered: str):
    return re.findall(
        r'<div class="cycle-model-row">'
        r'<span class="cycle-model-name" title="([^"]*)">([^<]*)</span>'
        r'<span class="cycle-model-tokens">([^<]*)</span>'
        r'</div>',
        rendered,
    )


def test_renders_models_under_claude_weekly_daily_quota(js):
    limits = [
        limit(duration=5, time_unit="小时", window_seconds=None, daily_usage=None, cycle_model_usage=None),
        limit(
            daily_usage=daily(),
            cycle_model_usage=cycle_usage([
                {"model": "claude-opus-4-6", "total_tokens": 18_420_000},
                {"model": "claude-sonnet-4-6", "total_tokens": 6_150_000},
            ]),
        ),
        limit(time_unit="天（Fable）", window_seconds=None, daily_usage=None, cycle_model_usage=None),
    ]
    rendered = js("renderCard(fixture)", card(limits))
    assert rendered.count('<div class="cycle-model-usage">') == 1
    rows = extract_cycle_rows(rendered)
    assert rows == [
        ("claude-opus-4-6", "claude-opus-4-6", "18.42 M"),
        ("claude-sonnet-4-6", "claude-sonnet-4-6", "6.15 M"),
    ]
    # Placed beneath limit-meta inside the 7-day daily-quota row.
    meta_idx = rendered.index('<div class="limit-meta">', rendered.index("daily-quota-row"))
    usage_idx = rendered.index('<div class="cycle-model-usage">')
    fable_idx = rendered.index("7 天（Fable）")
    assert meta_idx < usage_idx < fable_idx


def test_renders_models_under_antigravity_gemini_weekly_daily_quota(js):
    limits = [
        limit(duration=5, time_unit="Claude 模型 · 5小时", limit_type="PERCENT", window_seconds=None),
        limit(
            duration=7, time_unit="Claude 模型 · 周", limit_type="PERCENT",
            daily_usage=daily(percent=5, segment_percent=5),
            cycle_model_usage=None,
        ),
        limit(duration=5, time_unit="Gemini 模型 · 5小时", limit_type="PERCENT", window_seconds=None),
        limit(
            duration=7, time_unit="Gemini 模型 · 周", limit_type="PERCENT",
            daily_usage=daily(percent=12, segment_percent=12),
            cycle_model_usage=cycle_usage([
                {"model": "gemini-2.5-pro", "total_tokens": 9_300_000},
                {"model": "gemini-2.5-flash", "total_tokens": 1_250_000},
            ]),
        ),
    ]
    rendered = js("renderCard(fixture)", card(limits, type="antigravity", provider="Antigravity"))
    assert rendered.count('<div class="cycle-model-usage">') == 1
    assert extract_cycle_rows(rendered) == [
        ("gemini-2.5-pro", "gemini-2.5-pro", "9.30 M"),
        ("gemini-2.5-flash", "gemini-2.5-flash", "1.25 M"),
    ]
    gemini_idx = rendered.index("Gemini 模型 · 周")
    usage_idx = rendered.index('<div class="cycle-model-usage">')
    assert gemini_idx < usage_idx


@pytest.mark.parametrize("limit_overrides", [
    {"limit_type": "PERCENT", "time_unit": "Gemini 模型 · 周", "daily_usage": None},
    {"limit_type": "TOKENS_LIMIT", "duration": 7, "time_unit": "天", "daily_usage": None},
])
def test_renders_models_under_standard_limit_row_without_daily_usage(js, limit_overrides):
    l = limit(
        cycle_model_usage=cycle_usage([
            {"model": "claude-opus-4-6", "total_tokens": 4_500_000},
        ]),
        **limit_overrides,
    )
    rendered = js("renderCard(fixture)", card([l]))
    assert "daily-quota" not in rendered
    assert rendered.count('<div class="cycle-model-usage">') == 1
    assert extract_cycle_rows(rendered) == [
        ("claude-opus-4-6", "claude-opus-4-6", "4.50 M"),
    ]
    assert rendered.index('<div class="limit-meta">') < rendered.index('<div class="cycle-model-usage">')


@pytest.mark.parametrize("payload", [
    None,
    {"cycle_start": "2026-11-30T08:30:00+00:00", "cycle_end": "2026-12-07T08:30:00+00:00", "models": []},
    {"cycle_start": "2026-11-30T08:30:00+00:00", "cycle_end": "2026-12-07T08:30:00+00:00", "models": None},
    {"models": [
        {"model": "claude-opus-4-6", "total_tokens": 0},
        {"model": "claude-sonnet-4-6", "total_tokens": -500},
        {"model": "", "total_tokens": 500_000},
        {"model": "   ", "total_tokens": 500_000},
        {"model": "claude-haiku-4-5", "total_tokens": None},
        {"model": "claude-haiku-4-5", "total_tokens": "1000000"},
    ]},
])
@pytest.mark.parametrize("with_daily", [True, False])
def test_renders_nothing_when_cycle_model_usage_is_empty_or_invalid(js, payload, with_daily):
    l = limit(daily_usage=daily() if with_daily else None, cycle_model_usage=payload)
    assert js("renderCycleModelUsage(fixture)", l) == ""
    rendered = js("renderCard(fixture)", card([l]))
    assert "cycle-model-usage" not in rendered
    assert "cycle-model-row" not in rendered
    assert "title=" not in rendered


def test_renders_nothing_when_field_omitted_or_nonfinite(js):
    omitted = limit(daily_usage=daily())
    assert js("renderCycleModelUsage(fixture)", omitted) == ""
    assert "cycle-model-usage" not in js("renderCard(fixture)", card([omitted]))
    nonfinite = js(
        """renderCycleModelUsage({
          cycle_model_usage: {
            models: [
              { model: 'claude-a', total_tokens: NaN },
              { model: 'claude-b', total_tokens: Infinity },
              { model: 'claude-c', total_tokens: -Infinity },
            ]
          }
        })"""
    )
    assert nonfinite == ""


def test_filters_invalid_entries_and_preserves_valid_order(js):
    l = limit(
        daily_usage=daily(),
        cycle_model_usage=cycle_usage([
            {"model": "claude-opus-4-6", "total_tokens": 12_000_000},
            {"model": "zero-model", "total_tokens": 0},
            {"model": "   ", "total_tokens": 9_000_000},
            {"model": "claude-sonnet-4-6", "total_tokens": 3_400_000},
        ]),
    )
    rendered = js("renderCard(fixture)", card([l]))
    assert extract_cycle_rows(rendered) == [
        ("claude-opus-4-6", "claude-opus-4-6", "12.00 M"),
        ("claude-sonnet-4-6", "claude-sonnet-4-6", "3.40 M"),
    ]


@pytest.mark.parametrize("with_daily", [True, False])
def test_escapes_html_special_characters_in_model_names(js, with_daily):
    raw_name = 'claude-<script>alert("x")</script>&\'test\''
    expected_escaped = "claude-&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;&#39;test&#39;"
    l = limit(
        daily_usage=daily() if with_daily else None,
        cycle_model_usage=cycle_usage([{"model": raw_name, "total_tokens": 2_500_000}]),
    )
    rendered = js("renderCard(fixture)", card([l]))
    assert "<script>" not in rendered
    assert 'alert("x")' not in rendered
    assert (
        f'<span class="cycle-model-name" title="{expected_escaped}">{expected_escaped}</span>'
    ) in rendered


@pytest.mark.parametrize("tokens, expected_str, expected_html", [
    (1, "<0.01 M", "&lt;0.01 M"),
    (500, "<0.01 M", "&lt;0.01 M"),
    (9_999, "<0.01 M", "&lt;0.01 M"),
    (10_000, "0.01 M", "0.01 M"),
    (250_000, "0.25 M", "0.25 M"),
    (6_150_000, "6.15 M", "6.15 M"),
    (18_420_000, "18.42 M", "18.42 M"),
    (1_234_560_000, "1,234.56 M", "1,234.56 M"),
])
def test_token_formatting_small_fractional_and_large_counts(js, tokens, expected_str, expected_html):
    assert js("formatCycleTokens(fixture)", tokens) == expected_str
    l = limit(
        daily_usage=daily(),
        cycle_model_usage=cycle_usage([{"model": "claude-opus-4-6", "total_tokens": tokens}]),
    )
    rendered = js("renderCard(fixture)", card([l]))
    assert extract_cycle_rows(rendered) == [
        ("claude-opus-4-6", "claude-opus-4-6", expected_html),
    ]
    # Standard chart/table formatter remains unchanged.
    assert js("formatTokens(0)") == "0.00 M"


def test_css_uses_theme_tokens_and_supports_long_name_truncation():
    source = INDEX_HTML.read_text(encoding="utf-8")
    rules = {}
    for cls in ("cycle-model-usage", "cycle-model-row", "cycle-model-name", "cycle-model-tokens"):
        match = re.search(rf"\.{cls}\s*\{{([^}}]*)\}}", source, re.DOTALL)
        assert match is not None, f"missing CSS rule for .{cls}"
        body = match.group(1)
        rules[cls] = body
        # No hardcoded color literals — must come from theme CSS variables.
        assert not re.search(r"#[0-9a-fA-F]{3,8}\b", body), f"hardcoded hex in .{cls}"
        assert not re.search(r"\b(?:rgb|rgba|hsl|hsla)\(", body), f"hardcoded color fn in .{cls}"

    assert "border-left: 1px solid var(--hairline);" in rules["cycle-model-usage"]
    assert "color: var(--body);" in rules["cycle-model-row"]
    assert "min-width: 0;" in rules["cycle-model-name"]
    assert "overflow: hidden;" in rules["cycle-model-name"]
    assert "text-overflow: ellipsis;" in rules["cycle-model-name"]
    assert "white-space: nowrap;" in rules["cycle-model-name"]
    assert "font-family: var(--font-mono);" in rules["cycle-model-name"]
    assert "color: var(--ink);" in rules["cycle-model-name"]
    assert "flex-shrink: 0;" in rules["cycle-model-tokens"]
    assert "white-space: nowrap;" in rules["cycle-model-tokens"]
    assert "font-variant-numeric: tabular-nums;" in rules["cycle-model-tokens"]
    assert "color: var(--body);" in rules["cycle-model-tokens"]


def test_does_not_introduce_forbidden_daily_quota_artifacts(js):
    l = limit(
        daily_usage=daily(),
        cycle_model_usage=cycle_usage([
            {"model": "claude-opus-4-6", "total_tokens": 18_420_000},
        ]),
    )
    rendered = js("renderCard(fixture)", card([l]))
    for forbidden in (
        "daily-quota-note",
        "limit-pace",
        "daily-quota-popover",
        "斜纹",
        "周重置",
        "已观测",
        "基线",
        "数据截至",
    ):
        assert forbidden not in rendered
