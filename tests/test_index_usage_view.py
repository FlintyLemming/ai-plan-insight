import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"
NODE = shutil.which("node")

USAGE_TOOLTIP_RUNNER = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const elements = new Map();
function makeRect(idx) {
  return {
    listeners: {},
    getAttribute(name) { return name === 'data-idx' ? String(idx) : null; },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
  };
}
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, hidden: false, style: {}, dataset: {}, attributes: {}, listeners: {},
    innerHTML: '', clientWidth: 1000, offsetWidth: 320, offsetHeight: 120,
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    setAttribute(name, value) { this.attributes[name] = value; },
    getAttribute(name) { return this.attributes[name]; },
    querySelectorAll(selector) {
      if (id === 'usage-svg' && selector === '.usage-hover') {
        const html = element('usage-chart-container').innerHTML || '';
        const matches = [...html.matchAll(/class="usage-hover"\s+data-idx="(\d+)"/g)];
        this._hoverRects = matches.map(m => makeRect(Number(m[1])));
        return this._hoverRects;
      }
      return [];
    },
    querySelector() { return null; },
    closest() { return null; },
    contains() { return false; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 1000, height: 400 }; },
  });
  return elements.get(id);
}
const document = element('document');
document.getElementById = element;
document.visibilityState = 'visible';
const window = element('window');
window.innerWidth = 1280;
window.innerHeight = 800;
const context = vm.createContext({
  document, window, Date, Intl, URLSearchParams,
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


def run_usage_js(expression: str, fixture=None):
    source = read_index()
    script = re.findall(r"<script>([\s\S]*?)</script>", source)[-1]
    proc = subprocess.run(
        [NODE, "-e", USAGE_TOOLTIP_RUNNER],
        input=json.dumps({"script": script, "expression": expression, "fixture": fixture}),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def read_index() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def test_tab_bar_present():
    h = read_index()
    assert 'data-tab="balance"' in h
    assert 'data-tab="usage"' in h
    assert "订阅余额" in h
    assert "模型用量" in h


def test_tab_state_keys_in_localstorage():
    h = read_index()
    assert "ai-plan-insight:tab" in h


def test_usage_chart_view_container_present():
    h = read_index()
    assert 'id="usage-chart-view"' in h


def test_range_pills_present():
    h = read_index()
    assert "range-pill" in h
    assert "90天" in h
    assert "30天" in h
    assert "7天" in h
    assert "ai-plan-insight:usage-range" in h


def test_chart_renderer_and_palette_present():
    h = read_index()
    assert "function renderUsageChart" in h
    assert "USAGE_COLORS" in h
    assert "#2a78d6" in h   # palette present
    assert "#a09c92" in h   # "其他" color present


def test_chart_empty_state_message_present():
    h = read_index()
    assert "暂无用量数据" in h


def test_usage_fetch_and_refresh_wired():
    h = read_index()
    assert "function refreshUsageChart" in h
    assert "/api/usage/timeseries" in h


def test_usage_chart_view_has_full_width_layout():
    h = read_index()
    assert "#usage-chart-view" in h
    assert "#usage-chart-view {\n    width: 100%;" in h


def test_usage_chart_y_axis_has_room_for_wide_labels():
    h = read_index()
    chart_renderer = h[h.index("function renderUsageChart"):h.index("// Stacked bars")]
    # padL is assigned both a mobile value (132) and a desktop value (86).
    # The labels must fit at the smaller (desktop) padding.
    pad_values = [int(v) for v in re.findall(r"padL = \w+ \? (\d+) : (\d+)", chart_renderer)[0]]
    offset_match = re.search(r'x="\$\{padL - (\d+)\}"', chart_renderer)

    assert pad_values, "expected a mobile/desktop padL ternary"
    assert offset_match is not None
    # Use the smallest configured padL so the invariant holds on every viewport.
    label_anchor_x = min(pad_values) - int(offset_match.group(1))
    assert label_anchor_x >= 70


def test_usage_chart_segments_do_not_depend_on_day_model_color():
    h = read_index()
    start = h.index("function renderUsageChart")
    end = h.index("// Legend below the chart")
    bar_renderer = h[start:end]
    assert 'fill="${m.color}"' not in bar_renderer
    assert "${seriesColor(m.color)}" not in bar_renderer
    # Painted through the series token so the dark theme can re-step it.
    assert 'style="--seg:${seriesColor(segmentColor)}"' in bar_renderer


def test_usage_chart_legend_renders_below_svg():
    h = read_index()
    assert ".usage-legend {" in h
    assert "let legendHtml = '';" in h
    assert '<div class="usage-legend">' in h
    svg_template = h[h.index('<svg id="usage-svg"'):h.index('</svg>')]
    assert "legendHtml" not in svg_template


def test_usage_table_container_present_after_chart():
    h = read_index()
    assert 'id="usage-table-container"' in h
    chart_pos = h.index('id="usage-chart-container"')
    table_pos = h.index('id="usage-table-container"')
    assert table_pos > chart_pos


def test_usage_table_renderer_and_pagination_present():
    h = read_index()
    assert "function renderUsageTable" in h
    assert "tableAllModels" in h
    assert "renderUsageTable()" in h


def test_usage_table_page_size_persisted_in_localstorage():
    h = read_index()
    assert "ai-plan-insight:usage-table-page-size" in h
    assert "TABLE_PAGE_SIZES" in h
    assert "10" in h and "20" in h and "50" in h and "100" in h


def test_usage_table_columns_match_spec():
    h = read_index()
    assert "模型名" in h
    assert "输入 token" in h
    assert "输出 token" in h


def test_usage_table_model_cells_are_left_aligned():
    h = read_index()
    assert re.search(
        r"\.usage-table\s+td\.col-model\s*\{[^}]*text-align:\s*left;[^}]*\}",
        h,
        re.DOTALL,
    )


def test_usage_table_pagination_controls_present():
    h = read_index()
    assert "usage-page-btn" in h
    assert "上一页" in h
    assert "下一页" in h
    assert "usage-page-size-select" in h
    assert "buildPageNumbers" in h


def test_usage_table_empty_state_message_present():
    h = read_index()
    assert "usage-table-empty" in h


def test_balance_tab_always_v2():
    h = read_index()
    assert "balance-v2" not in h  # no balance-v2 tab anymore
    assert "balanceSource" not in h  # variable removed


def test_balance_refresh_uses_v2():
    h = read_index()
    # balance tab triggers refreshV2; old /api/usage (v1) no longer referenced
    assert "/api/usage/v2" in h
    assert "refreshV2" in h


def test_usage_chart_uses_status_v2():
    h = read_index()
    assert "/api/status/v2" in h
    # v1 status endpoint no longer referenced from the page
    assert "fetch('/api/status')" not in h and 'fetch("/api/status")' not in h


def test_instance_errors_banner_present():
    h = read_index()
    assert "instance_errors" in h


def test_usage_refresh_clears_global_loading_indicators():
    # Loading directly into the usage tab must clear the header placeholders
    # ("加载中..." / "正在获取数据..."), which are otherwise only handled by the
    # balance-tab refresh paths.
    h = read_index()
    fn = h[h.index("async function refreshUsageChart"):h.index("function renderStaleSources")]
    assert "getElementById('loading')" in fn
    assert "getElementById('updated')" in fn
    assert "last_updated" in fn


def test_model_focus_tags_bars_legend_and_table():
    # Hovering a legend item or a table row focuses one model across the
    # chart, so all three need a data-model hook to match on.
    h = read_index()
    assert 'barsSvg += `<rect data-model="${escapeHtml(m.label)}"' in h
    assert '<div class="usage-legend-item" data-model="${escapeHtml(m.label)}">' in h
    assert '<tr data-model="${escapeHtml(chartGroupFor(m.label))}">' in h


def test_model_focus_maps_untracked_models_to_other():
    # The table lists every model, the chart only the top 8 plus "其他", so a
    # row outside the top 8 has to focus the "其他" segment.
    h = read_index()
    assert "const USAGE_OTHER_LABEL = '其他';" in h
    fn = h[h.index("function chartGroupFor"):h.index("function setActiveUsageModel")]
    assert "lastUsageModels.some(m => m.label === label)" in fn
    assert "USAGE_OTHER_LABEL" in fn


def test_model_focus_dim_styles_are_pointer_only():
    # There is no hover on touch, so the dim rules must not stick there.
    h = read_index()
    block = h[h.index("@media (hover: hover) {"):]
    block = block[:block.index("\n  }\n")]
    assert "#usage-svg.has-active rect[data-model]:not(.is-active)" in block
    assert ".usage-legend.has-active .usage-legend-item:not(.is-active)" in block


def test_model_focus_is_delegated_on_stable_containers():
    # Both containers outlive every re-render, so paging the table or
    # resizing the chart must not need a re-bind.
    h = read_index()
    assert "['usage-chart-container', 'usage-table-container'].forEach(id => {" in h
    fn = h[h.index("function setActiveUsageModel"):h.index("// Delegated once")]
    assert "classList.toggle('has-active'" in fn
    assert "classList.toggle('is-active'" in fn


def test_auto_refresh_runs_every_30s_for_both_tabs_and_on_tab_return():
    h = read_index()
    assert "数据每 30 秒自动刷新" in h
    assert "const AUTO_REFRESH_INTERVAL_MS = 30000;" in h
    fn = h[h.index("function refreshActiveTab"):h.index("async function initTabs")]
    assert "if (activeTab === 'balance') return refreshV2();" in fn
    assert "if (activeTab === 'usage') return refreshUsageChart();" in fn
    assert "setInterval(" in fn
    assert "document.addEventListener('visibilitychange'" in h
    assert "window.addEventListener('focus'" in h
    assert "window.addEventListener('pageshow'" in h
    assert "window.addEventListener('online'" in h


def test_refresh_fetches_disable_browser_cache():
    h = read_index()
    assert "fetch('/api/usage/v2', { cache: 'no-store' })" in h
    assert "fetch('/api/status/v2', { cache: 'no-store' })" in h
    assert "fetch(`/api/usage/timeseries?${query}`, { cache: 'no-store', signal })" in h
    assert "fetch('/api/sources/stale', { cache: 'no-store' })" in h
    assert "fetch('/api/notices', { cache: 'no-store' })" in h


def test_init_tabs_runs_after_state_declarations_and_preserves_table_page():
    h = read_index()
    init_call_pos = h.rindex("initTabs();")
    for decl in (
        "let usageRange =",
        "let tableCurrentPage =",
        "let lastUsageData =",
        "let activeUsageModel =",
        "let latestV2Data =",
    ):
        assert h.index(decl) < init_call_pos
    chart_fn = h[h.index("function renderUsageChart"):h.index("// Stacked bars")]
    assert "tableCurrentPage = 1;" not in chart_fn
    start = h.index("function applyUsageRange")
    range_fn = h[start:h.index("}", start) + 1]
    assert "tableCurrentPage = 1;" in range_fn


def test_usage_tooltip_header_styles_align_date_and_total():
    h = read_index()
    date_rule = re.search(r"\.usage-tooltip-date\s*\{([^}]*)\}", h, re.DOTALL)
    total_rule = re.search(r"\.usage-tooltip-total\s*\{([^}]*)\}", h, re.DOTALL)
    assert date_rule is not None
    assert "display: flex;" in date_rule.group(1)
    assert "justify-content: space-between;" in date_rule.group(1)
    assert total_rule is not None
    assert "font-variant-numeric: tabular-nums;" in total_rule.group(1)


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_usage_tooltip_shows_daily_total_next_to_date():
    fixture = {
        "range_days": 7,
        "days": [
            {"date": "2026-12-10", "models": []},
            {
                "date": "2026-12-11",
                "models": [
                    {
                        "label": "其他",
                        "raw_ids": ["other"],
                        "input_tokens": 2_980_000,
                        "output_tokens": 80_000,
                        "cache_read_tokens": 20_490_000,
                        "cache_write_tokens": 0,
                        "reasoning_tokens": 10_000,
                        "total": 23_560_000,
                    },
                    {
                        "label": "deepseek-v4.1-flash-1017",
                        "raw_ids": ["deepseek-v4.1-flash-1017"],
                        "input_tokens": 2_790_000,
                        "output_tokens": 1_770_000,
                        "cache_read_tokens": 511_460_000,
                        "cache_write_tokens": 800_000,
                        "reasoning_tokens": 50_000,
                        "total": 516_880_000,
                    },
                    {
                        "label": "gemini-4-neon",
                        "raw_ids": ["gemini-4-neon"],
                        "input_tokens": 5_060_000,
                        "output_tokens": 200_000,
                        "cache_read_tokens": 73_430_000,
                        "cache_write_tokens": 0,
                        "reasoning_tokens": 200_000,
                        "total": 78_890_000,
                    },
                    {
                        "label": "gpt-6.2-sol",
                        "raw_ids": ["gpt-6.2-sol"],
                        "input_tokens": 13_330_000,
                        "output_tokens": 530_000,
                        "cache_read_tokens": 254_870_000,
                        "cache_write_tokens": 0,
                        "reasoning_tokens": 120_000,
                        "total": 268_850_000,
                    },
                ],
            },
        ],
        "models": [
            {"label": "deepseek-v4.1-flash-1017", "color": "#eda100", "grand_total": 516_880_000, "share_pct": 58.2},
            {"label": "gpt-6.2-sol", "color": "#008300", "grand_total": 268_850_000, "share_pct": 30.3},
            {"label": "gemini-4-neon", "color": "#2a78d6", "grand_total": 78_890_000, "share_pct": 8.9},
            {"label": "其他", "color": "#a09c92", "grand_total": 23_560_000, "share_pct": 2.6},
        ],
        "all_models": [],
    }
    tooltip_html = run_usage_js(
        """(() => {
          renderUsageChart(fixture);
          const rects = element('usage-svg')._hoverRects;
          rects[1].listeners.mousemove[0]({ clientX: 500, clientY: 180 });
          return element('usage-tooltip').innerHTML;
        })()""",
        fixture,
    )
    header_match = re.search(r'<div class="usage-tooltip-date">([\s\S]*?)</div>', tooltip_html)
    assert header_match is not None
    header = header_match.group(1)
    assert "12月11日" in header
    assert '<span class="usage-tooltip-total">总计 888.18 M</span>' in header
    assert "共 516.88 M" in tooltip_html
    assert "共 23.56 M" in tooltip_html


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_usage_tooltip_omits_daily_total_on_empty_day():
    fixture = {
        "range_days": 7,
        "days": [
            {"date": "2026-12-10", "models": []},
            {
                "date": "2026-12-11",
                "models": [
                    {
                        "label": "gpt-6.2-sol",
                        "raw_ids": ["gpt-6.2-sol"],
                        "input_tokens": 1_000_000,
                        "output_tokens": 500_000,
                        "cache_read_tokens": 0,
                        "cache_write_tokens": 0,
                        "reasoning_tokens": 0,
                        "total": 1_500_000,
                    },
                ],
            },
        ],
        "models": [
            {"label": "gpt-6.2-sol", "color": "#008300", "grand_total": 1_500_000, "share_pct": 100.0},
        ],
        "all_models": [],
    }
    tooltip_html = run_usage_js(
        """(() => {
          renderUsageChart(fixture);
          const rects = element('usage-svg')._hoverRects;
          rects[0].listeners.mousemove[0]({ clientX: 200, clientY: 180 });
          return element('usage-tooltip').innerHTML;
        })()""",
        fixture,
    )
    header_match = re.search(r'<div class="usage-tooltip-date">([\s\S]*?)</div>', tooltip_html)
    assert header_match is not None
    header = header_match.group(1)
    assert "12月10日" in header
    assert "usage-tooltip-total" not in header
    assert "总计" not in header
    assert "无用量" in tooltip_html
