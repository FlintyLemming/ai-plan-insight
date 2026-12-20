"""Node-driven tests for the usage-tab custom range and hourly drill-down
in ai_plan_insight/index.html.

The per-message event list has been removed from the drill-down panel; these
tests cover the hourly chart, tooltip, summary/diff note, source exclusion and
auto-refresh behavior, and guard against any event-list UI or
`/api/usage/events` request returning to the dashboard.

Same harness pattern as tests/test_index_usage_view.py (inline <script> run
under node with a minimal DOM stub), extended with a scriptable fetch mock,
in-memory localStorage and real AbortController support so the async fetch
paths can be exercised end to end.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

INDEX_HTML = Path(__file__).resolve().parents[1] / "ai_plan_insight" / "index.html"
NODE = shutil.which("node")

DRILLDOWN_RUNNER = r"""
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
    innerHTML: '', value: '', clientWidth: 1000, offsetWidth: 320, offsetHeight: 120,
    classList: { _set: new Set(), toggle(c, on) { if (on === undefined ? !this._set.has(c) : on) this._set.add(c); else this._set.delete(c); }, add() {}, remove() {} },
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
    querySelector(selector) {
      if (selector === '.usage-source-reset') {
        this._resetBtn ||= { attributes: {}, setAttribute(n, v) { this.attributes[n] = v; } };
        return this._resetBtn;
      }
      return null;
    },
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
const storage = new Map(Object.entries(input.storage || {}));
const localStorage = {
  getItem(k) { return storage.has(k) ? storage.get(k) : null; },
  setItem(k, v) { storage.set(k, String(v)); },
  removeItem(k) { storage.delete(k); },
};
const fetchCalls = [];
function fetchMock(url, opts) {
  fetchCalls.push({ url: String(url), method: (opts && opts.method) || 'GET' });
  if (input.fetches && Object.prototype.hasOwnProperty.call(input.fetches, url)) {
    const body = input.fetches[url];
    if (body && typeof body === 'object' && Object.prototype.hasOwnProperty.call(body, '__status')) {
      return Promise.resolve({ ok: false, status: body.__status, json: () => Promise.resolve({ detail: 'boom' }) });
    }
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  }
  // Default: permissive empty payloads for the status / stale-source calls.
  if (String(url).startsWith('/api/status/v2')) {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ enabled: false, instance_errors: {} }) });
  }
  if (String(url).startsWith('/api/sources/stale')) {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve([]) });
  }
  if (String(url).startsWith('/api/notices')) {
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({}) });
}
const context = vm.createContext({
  document, window, Date, Intl, URLSearchParams, AbortController,
  location: { search: '', pathname: '/' }, history: { replaceState() {} },
  localStorage,
  setInterval() { return 1; }, clearInterval() {}, setTimeout, clearTimeout,
  fetch: fetchMock,
  fixture: input.fixture, fetchCalls, storage, element,
});
vm.runInContext(input.script, context);
Promise.resolve().then(() => vm.runInContext(input.expression, context)).then(result => {
  process.stdout.write(JSON.stringify({ result, storage: Object.fromEntries(storage), fetchCalls }));
});
"""


def read_index() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def run_drilldown_js(expression: str, fixture=None, fetches=None, storage=None):
    source = read_index()
    script = re.findall(r"<script>([\s\S]*?)</script>", source)[-1]
    proc = subprocess.run(
        [NODE, "-e", DRILLDOWN_RUNNER],
        input=json.dumps({
            "script": script,
            "expression": expression,
            "fixture": fixture,
            "fetches": fetches or {},
            "storage": storage or {},
        }),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)


def make_daily_fixture():
    return {
        "range_days": 2,
        "days": [
            {
                "date": "2026-12-18",
                "has_events": False,
                "event_count": 0,
                "models": [{
                    "label": "gpt-6.2-sol", "raw_ids": ["gpt-6.2-sol"],
                    "input_tokens": 1_000_000, "output_tokens": 0, "total": 1_000_000,
                }],
            },
            {
                "date": "2026-12-19",
                "has_events": True,
                "event_count": 3,
                "models": [
                    {
                        "label": "gpt-6.2-sol", "raw_ids": ["gpt-6.2-sol"],
                        "input_tokens": 2_000_000, "output_tokens": 0, "total": 2_000_000,
                    },
                    {
                        "label": "其他", "raw_ids": ["mystery"],
                        "input_tokens": 500_000, "output_tokens": 0, "total": 500_000,
                    },
                ],
            },
        ],
        "models": [
            {"label": "gpt-6.2-sol", "color": "#d25792", "grand_total": 3_000_000, "share_pct": 66.7},
            {"label": "其他", "color": "#8a877c", "grand_total": 1_500_000, "share_pct": 33.3},
        ],
        "all_models": [],
        "sources": [
            {"source_id": "m1", "label": "MacBook"},
            {"source_id": "m2", "label": None},
        ],
    }


def make_hourly_fixture(has_events=True, date="2026-12-19"):
    if not has_events:
        return {"date": date, "has_events": False, "event_count": 0, "hours": [
            {"hour": h, "total": 0, "models": []} for h in range(24)
        ]}
    hours = [{"hour": h, "total": 0, "models": []} for h in range(24)]
    hours[9] = {
        "hour": 9,
        "total": 500_000,
        "models": [
            {"label": "gpt-6.2-sol", "raw_ids": ["gpt-6.2-sol"],
             "input_tokens": 250_000, "output_tokens": 50_000,
             "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
             "total": 300_000},
            {"label": "other-model", "raw_ids": ["other-model"],
             "input_tokens": 200_000, "output_tokens": 0,
             "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
             "total": 200_000},
        ],
    }
    hours[21] = {
        "hour": 21,
        "total": 1_500_000,
        "models": [{
            "label": "gpt-6.2-sol", "raw_ids": ["gpt-6.2-sol"],
            "input_tokens": 1_500_000, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
            "total": 1_500_000,
        }],
    }
    return {"date": date, "has_events": True, "event_count": 3, "hours": hours}


# ── static wiring ─────────────────────────────────────────────


def test_custom_range_and_drilldown_markup_present():
    h = read_index()
    assert 'id="usage-custom-range"' in h
    assert 'id="usage-custom-from"' in h and 'type="date"' in h
    assert 'id="usage-custom-to"' in h
    assert 'id="usage-custom-apply"' in h
    assert "ai-plan-insight:usage-custom-range" in h
    assert 'id="usage-hourly-panel"' in h
    assert "该日期只有旧版按日汇总数据，没有逐条事件，无法查看小时明细。" in h
    assert "点击柱子查看小时明细" in h
    assert "点击查看小时明细" in h and "旧版日汇总 · 无小时明细" in h
    # hourly panel sits between the daily chart panel and the model table
    chart_pos = h.index('id="usage-chart-container"')
    hourly_pos = h.index('id="usage-hourly-panel"')
    table_pos = h.index('id="usage-table-container"')
    assert chart_pos < hourly_pos < table_pos
    # hourly SVG participates in model-focus styling
    assert "#usage-hourly-svg rect[data-model] { fill: var(--seg); }" in h
    assert "#usage-hourly-svg.has-active rect[data-model]:not(.is-active)" in h


def test_per_message_event_list_completely_removed():
    h = read_index()
    for token in (
        "逐条记录",
        "该时段没有逐条记录",
        "usage-events",
        "usage-event-",
        "usage-events-toggle",
        "usage-events-section",
        "usage-hour-chip",
        "USAGE_EVENTS_PAGE_SIZE",
        "usageEventsPageBounds",
        "renderUsageEventRows",
        "usageEventTimeLabel",
        "usageEventSourceLabel",
        "resetUsageEventsState",
        "cancelUsageEventsRequest",
        "renderUsageEvents",
        "fetchUsageEvents",
        "toggleUsageEvents",
        "usageEventsExpanded",
        "usageEventsToken",
        "usageEventsController",
        "usageEventsItems",
        "usageEventsTotal",
        "usageEventsLoading",
        "usageEventsError",
        "usageEventsPage",
        "selectedUsageHour",
        "selectUsageHour",
        "highlightIdx",
        "usageHourlyLoading",
        "/api/usage/events",
        "按时间排序",
        "点击小时柱可筛选时段",
        "清除时段筛选",
    ):
        assert token not in h, f"removed event-list artifact still present: {token}"


def test_custom_range_and_drilldown_present_in_html_only_once():
    # Ensure we did not accidentally duplicate the daily chart function.
    h = read_index()
    assert h.count("function renderUsageChart") == 1
    assert h.count("function refreshUsageChart") == 1


# ── custom range ──────────────────────────────────────────────


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_custom_range_validation():
    cases = {
        "ok": "validateUsageCustomRange('2026-12-01', '2026-12-19')",
        "missing": "validateUsageCustomRange('', '2026-12-19')",
        "reversed": "validateUsageCustomRange('2026-12-19', '2026-12-01')",
        "impossible": "validateUsageCustomRange('2026-02-30', '2026-03-01')",
        "malformed": "validateUsageCustomRange('2026/12/01', '2026-12-19')",
        "leap_ok": "validateUsageCustomRange('2024-01-01', '2024-12-31')",
        "too_long": "validateUsageCustomRange('2024-01-01', '2025-01-01')",
    }
    out = run_drilldown_js(
        "(() => {" + "; ".join(
            f"var {k} = {expr};" for k, expr in cases.items()
        ) + "; return {" + ", ".join(cases) + "}; })()"
    )["result"]
    assert out["ok"] == {"ok": True, "from": "2026-12-01", "to": "2026-12-19"}
    assert out["missing"]["ok"] is False and "日期" in out["missing"]["error"]
    assert out["reversed"]["ok"] is False
    assert out["impossible"]["ok"] is False
    assert out["malformed"]["ok"] is False
    assert out["leap_ok"]["ok"] is True  # 366 days inclusive allowed
    assert out["too_long"]["ok"] is False and "366" in out["too_long"]["error"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_usage_range_params_build_custom_and_days_urls():
    out = run_drilldown_js("""(() => {
      usageRange = 30;
      var daysUrl = usageRangeParams().toString();
      usageCustomRange = { from: '2026-12-01', to: '2026-12-19' };
      excludedUsageSources.add('m2');
      excludedUsageSources.add('m1');
      var custom = usageRangeParams();
      [...excludedUsageSources].sort().forEach(id => custom.append('exclude_source_id', id));
      return { daysUrl, customUrl: custom.toString(), customParams: usageRangeParams().toString() };
    })()""")["result"]
    assert out["daysUrl"] == "days=30"
    assert out["customParams"] == "from=2026-12-01&to=2026-12-19"
    assert out["customUrl"] == "from=2026-12-01&to=2026-12-19&exclude_source_id=m1&exclude_source_id=m2"


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_custom_range_apply_persists_to_localstorage_and_refreshes():
    fixture = make_daily_fixture()
    url = "/api/usage/timeseries?from=2026-12-01&to=2026-12-19"
    out = run_drilldown_js(
        """(async () => {
          element('usage-custom-from').value = '2026-12-01';
          element('usage-custom-to').value = '2026-12-19';
          applyUsageCustomRange(element('usage-custom-from').value, element('usage-custom-to').value);
          await new Promise(r => setTimeout(r, 0));
          return {
            range: usageCustomRange,
            active: element('usage-custom-range').classList._set.has('active'),
            errorHidden: element('usage-custom-error').hidden,
            stats: element('usage-stats').innerHTML,
          };
        })()""",
        fixture=fixture,
        fetches={url: fixture},
    )
    result = out["result"]
    assert result["range"] == {"from": "2026-12-01", "to": "2026-12-19"}
    assert result["active"] is True
    assert result["errorHidden"] is True
    assert "共 2 天" in result["stats"] and "近 2 天" not in result["stats"]
    assert json.loads(out["storage"]["ai-plan-insight:usage-custom-range"]) == {
        "from": "2026-12-01", "to": "2026-12-19",
    }
    assert any("from=2026-12-01&to=2026-12-19" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_invalid_custom_range_shows_inline_error_and_does_not_fetch():
    out = run_drilldown_js(
        """(() => {
          applyUsageCustomRange('2026-12-19', '2026-12-01');
          return {
            range: usageCustomRange,
            error: element('usage-custom-error').textContent,
            errorHidden: element('usage-custom-error').hidden,
            active: element('usage-custom-range').classList._set.has('active'),
          };
        })()"""
    )
    assert out["result"]["range"] is None
    assert out["result"]["errorHidden"] is False
    assert "开始日期不能晚于结束日期" in out["result"]["error"]
    assert out["result"]["active"] is False
    assert not any("/api/usage/timeseries" in c["url"] for c in out["fetchCalls"])
    assert "ai-plan-insight:usage-custom-range" not in out["storage"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_invalid_apply_keeps_typed_dates_for_correction():
    out = run_drilldown_js(
        """(() => {
          element('usage-custom-from').value = '2026-12-19';
          element('usage-custom-to').value = '2026-12-01';
          applyUsageCustomRange('2026-12-19', '2026-12-01');
          const kept = { from: element('usage-custom-from').value, to: element('usage-custom-to').value };
          // typing again clears the message
          element('usage-custom-from').listeners.input[0]();
          return {
            kept,
            errorHiddenAfterEdit: element('usage-custom-error').hidden,
            errorAfterEdit: element('usage-custom-error').textContent,
            range: usageCustomRange,
          };
        })()"""
    )["result"]
    assert out["kept"] == {"from": "2026-12-19", "to": "2026-12-01"}
    assert out["errorHiddenAfterEdit"] is True
    assert out["errorAfterEdit"] == ""
    assert out["range"] is None


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_custom_range_restored_from_localstorage_on_load():
    fixture = make_daily_fixture()
    stored = json.dumps({"from": "2026-12-01", "to": "2026-12-19"})
    out = run_drilldown_js(
        """(() => ({
          range: usageCustomRange,
          fromVal: element('usage-custom-from').value,
          toVal: element('usage-custom-to').value,
          active: element('usage-custom-range').classList._set.has('active'),
        }))()""",
        fixture=fixture,
        storage={"ai-plan-insight:usage-custom-range": stored},
    )
    assert out["result"] == {
        "range": {"from": "2026-12-01", "to": "2026-12-19"},
        "fromVal": "2026-12-01",
        "toVal": "2026-12-19",
        "active": True,
    }


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_clicking_pill_exits_custom_mode():
    fixture = make_daily_fixture()
    stored = json.dumps({"from": "2026-12-01", "to": "2026-12-19"})
    out = run_drilldown_js(
        """(async () => {
          applyUsageRange(7);
          await new Promise(r => setTimeout(r, 0));
          return {
            range: usageCustomRange,
            usageRange,
            active: element('usage-custom-range').classList._set.has('active'),
          };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/timeseries?days=7": fixture},
        storage={"ai-plan-insight:usage-custom-range": stored},
    )
    assert out["result"]["range"] is None
    assert out["result"]["usageRange"] == 7
    assert out["result"]["active"] is False
    assert "ai-plan-insight:usage-custom-range" not in out["storage"]
    assert out["storage"]["ai-plan-insight:usage-range"] == "7"
    assert any(c["url"] == "/api/usage/timeseries?days=7" for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_refresh_uses_days_url_in_pill_mode():
    fixture = make_daily_fixture()
    out = run_drilldown_js(
        """(async () => {
          refreshUsageChart();
          await new Promise(r => setTimeout(r, 0));
          return element('usage-stats').innerHTML;
        })()""",
        fixture=fixture,
        fetches={"/api/usage/timeseries?days=90": fixture},
    )
    assert "近 2 天" in out["result"]
    assert any(c["url"] == "/api/usage/timeseries?days=90" for c in out["fetchCalls"])


# ── daily tooltip hints ───────────────────────────────────────


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_daily_tooltip_shows_drilldown_hints():
    fixture = make_daily_fixture()
    tips = run_drilldown_js(
        """(() => {
          renderUsageChart(fixture);
          const rects = element('usage-svg')._hoverRects;
          return rects.map(r => { r.listeners.mousemove[0]({ clientX: 100, clientY: 100 }); return element('usage-tooltip').innerHTML; });
        })()""",
        fixture=fixture,
    )["result"]
    # 2026-12-18: legacy-only day with usage -> explains no hourly detail
    assert "旧版日汇总 · 无小时明细" in tips[0]
    assert "点击查看小时明细" not in tips[0]
    # 2026-12-19: event-backed day -> click affordance
    assert "点击查看小时明细" in tips[1]
    assert "旧版日汇总 · 无小时明细" not in tips[1]


# ── hourly drill-down ─────────────────────────────────────────


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_panel_renders_chart_summary_and_other_rollup():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    url = "/api/usage/hourly?date=2026-12-19"
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return {
            hidden: element('usage-hourly-panel').hidden,
            panelHtml: element('usage-hourly-panel').innerHTML,
            chartHtml: element('usage-hourly-chart-container').innerHTML,
            selected: selectedUsageDate,
            model: lastUsageHourlyModel && {
              segments: lastUsageHourlyModel.segments,
              col9: lastUsageHourlyModel.columns[9].models,
              col10: lastUsageHourlyModel.columns[10].models,
            },
            dailyHtml: element('usage-chart-container').innerHTML,
          };
        })()""",
        fixture=fixture,
        fetches={url: hourly},
    )
    r = out["result"]
    assert r["selected"] == "2026-12-19"
    assert r["hidden"] is False
    chart = r["chartHtml"]
    assert 'id="usage-hourly-svg"' in chart
    assert 'class="usage-hover usage-hourly-hover"' in chart
    # 24 hover columns, x labels 00/02/...
    assert chart.count('usage-hourly-hover') == 24
    assert ">00</text>" in chart and ">02</text>" in chart
    # same model colors as the daily chart; unknown hourly labels collapse to 其他
    assert r["model"]["segments"] == [
        {"label": "gpt-6.2-sol", "color": "#d25792"},
        {"label": "其他", "color": "#8a877c"},
    ]
    assert [m["label"] for m in r["model"]["col9"]] == ["gpt-6.2-sol", "其他"]
    assert {m["label"] for m in r["model"]["col9"]} == {"gpt-6.2-sol", "其他"}
    # hourly bars carry data-model and the series token; 其他 merges into one band
    assert 'data-model="gpt-6.2-sol"' in chart
    assert 'data-model="其他"' in chart
    assert 'style="--seg:var(--series-6)"' in chart  # #d25792 -> series-6
    assert 'style="--seg:var(--series-other)"' in chart
    # no hourly column-selection overlay remains after removing hour filtering
    assert "usage-selected-col" not in chart
    # summary: hourly sum 160 + 2,000,000 vs daily total 2,500,000 -> diff note
    assert "小时合计 2.00 M" in chart
    assert "当日总计 2.50 M" in chart
    assert "差额 0.50 M" in chart
    assert "来自仅有日汇总的设备（无小时明细）" in chart
    # no per-message event section or toggle in the panel
    assert "usage-events-section" not in r["panelHtml"]
    assert "usage-events-toggle" not in r["panelHtml"]
    assert "逐条记录" not in r["panelHtml"]
    # selected day column highlighted in the daily chart
    assert 'class="usage-selected-col"' in r["dailyHtml"]
    urls = [c["url"] for c in out["fetchCalls"]]
    assert url in urls
    assert not any("/api/usage/events" in u for u in urls)


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_panel_header_has_date_and_weekday():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-hourly-panel').innerHTML;
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    panel = out["result"]
    assert "2026-12-19" in panel
    assert "周六" in panel
    assert "每小时用量" in panel
    assert "usage-hourly-close" in panel
    assert "usage-events-section" not in panel
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_panel_legacy_day_shows_message_and_no_events():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=False)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-18');
          await new Promise(r => setTimeout(r, 5));
          return {
            chartHtml: element('usage-hourly-chart-container').innerHTML,
            panelHtml: element('usage-hourly-panel').innerHTML,
            hidden: element('usage-hourly-panel').hidden,
          };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-18": hourly},
    )
    r = out["result"]
    assert r["hidden"] is False
    assert r["chartHtml"] == (
        '<div class="usage-hourly-empty">该日期只有旧版按日汇总数据，没有逐条事件，无法查看小时明细。</div>'
    )
    assert "usage-events-section" not in r["panelHtml"]
    assert "逐条记录" not in r["panelHtml"]
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_summary_has_no_note_when_equal_to_day_total():
    fixture = make_daily_fixture()
    # make the day's daily total equal to the hourly sum (500,000)
    fixture["days"][1]["models"] = [{
        "label": "gpt-6.2-sol", "raw_ids": ["gpt-6.2-sol"],
        "input_tokens": 500_000, "output_tokens": 0, "total": 500_000,
    }]
    hourly = make_hourly_fixture(has_events=True)
    hourly["hours"][21] = {"hour": 21, "total": 0, "models": []}
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-hourly-chart-container').innerHTML;
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    html = out["result"]
    assert "小时合计 0.50 M" in html
    assert "当日总计" not in html
    assert "差额" not in html
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_clicking_same_day_again_collapses_panel():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          const rect = element('usage-svg')._hoverRects[1];
          rect.listeners.click[0]();
          await new Promise(r => setTimeout(r, 5));
          const opened = { date: selectedUsageDate, hidden: element('usage-hourly-panel').hidden };
          const rect2 = element('usage-svg')._hoverRects[1];
          rect2.listeners.click[0]();
          await new Promise(r => setTimeout(r, 0));
          return {
            opened,
            closed: { date: selectedUsageDate, hidden: element('usage-hourly-panel').hidden, html: element('usage-hourly-panel').innerHTML },
            dailyHtml: element('usage-chart-container').innerHTML,
          };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    r = out["result"]
    assert r["opened"] == {"date": "2026-12-19", "hidden": False}
    assert r["closed"] == {"date": None, "hidden": True, "html": ""}
    assert "usage-selected-col" not in r["dailyHtml"]
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_close_button_collapses_and_selection_survives_refresh():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          // re-render with data that still contains the day: selection stays
          renderUsageChart(fixture);
          const afterRerender = { date: selectedUsageDate, hidden: element('usage-hourly-panel').hidden };
          // container click delegation on the close button
          const closeTarget = { closest(sel) { return sel === '.usage-hourly-close' ? this : null; } };
          element('usage-hourly-panel').listeners.click[0]({ target: closeTarget });
          return {
            afterRerender,
            afterClose: { date: selectedUsageDate, hidden: element('usage-hourly-panel').hidden },
          };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    r = out["result"]
    assert r["afterRerender"] == {"date": "2026-12-19", "hidden": False}
    assert r["afterClose"] == {"date": None, "hidden": True}
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_selection_closes_when_day_drops_out_of_range():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          const narrower = Object.assign({}, fixture, { days: [fixture.days[0]] });
          renderUsageChart(narrower);
          return { date: selectedUsageDate, hidden: element('usage-hourly-panel').hidden };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    assert out["result"] == {"date": None, "hidden": True}


def make_scoped_fixture():
    """Daily fixture whose full-range all_models differs from the day/hour rows."""
    fixture = make_daily_fixture()
    fixture["all_models"] = [
        {
            "label": "range-only-model", "color": "#64871e",
            "input_tokens": 9_000_000, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
            "grand_total": 9_000_000, "share_pct": 75.0,
            "cost_usd": 12.34, "cost_partial": False,
        },
        {
            "label": "gpt-6.2-sol", "color": "#d25792",
            "input_tokens": 3_000_000, "output_tokens": 0,
            "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
            "grand_total": 3_000_000, "share_pct": 25.0,
            "cost_usd": 5.67, "cost_partial": False,
        },
    ]
    return fixture


def _hour_rect(idx: int) -> str:
    return (
        "{ getAttribute(n) { return n === 'data-idx' ? '" + str(idx) + "' : null; }, "
        "closest(sel) { return sel === '.usage-hourly-hover' ? this : null; } }"
    )


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_day_and_hour_selection_scope_model_details_table():
    fixture = make_scoped_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          const fullTable = element('usage-table-container').innerHTML;
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          const dayTable = element('usage-table-container').innerHTML;
          const hourRect9 = __RECT9__;
          element('usage-hourly-panel').listeners.click[0]({ target: hourRect9 });
          const hour9Sel = selectedHour;
          const hour9Chart = element('usage-hourly-chart-container').innerHTML;
          const hour9Table = element('usage-table-container').innerHTML;
          const hourRect21 = __RECT21__;
          element('usage-hourly-panel').listeners.click[0]({ target: hourRect21 });
          const hour21Sel = selectedHour;
          const hour21Chart = element('usage-hourly-chart-container').innerHTML;
          const hour21Table = element('usage-table-container').innerHTML;
          // Clicking the same hour again clears back to the day aggregate.
          element('usage-hourly-panel').listeners.click[0]({ target: hourRect21 });
          const clearedSel = selectedHour;
          const clearedChart = element('usage-hourly-chart-container').innerHTML;
          const clearedTable = element('usage-table-container').innerHTML;
          return {
            fullTable, dayTable, hour9Sel, hour9Chart, hour9Table,
            hour21Sel, hour21Chart, hour21Table,
            clearedSel, clearedChart, clearedTable,
          };
        })()""".replace("__RECT9__", _hour_rect(9)).replace("__RECT21__", _hour_rect(21)),
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    r = out["result"]
    # Full-range table before drilling down.
    assert "range-only-model" in r["fullTable"]
    assert "按总用量排序 · 悬停一行可在图中定位" in r["fullTable"]
    assert "usage-table-scope-badge" not in r["fullTable"]

    # Opening a day scopes the table to that day's aggregate (cost is —).
    assert "range-only-model" not in r["dayTable"]
    assert "gpt-6.2-sol" in r["dayTable"] and "其他" in r["dayTable"]
    assert "2026-12-19 周六" in r["dayTable"]
    assert "仅显示该日各模型汇总" in r["dayTable"]
    assert "查看全部" in r["dayTable"]
    assert '<td class="num col-cost">—</td>' in r["dayTable"]

    # Selecting hour 9 highlights the column and scopes the table to that hour.
    assert r["hour9Sel"] == 9
    assert "usage-hourly-selected-col" in r["hour9Chart"]
    assert 'data-selected-idx="9"' in r["hour9Chart"]
    assert "2026-12-19 09:00" in r["hour9Table"]
    assert "仅显示该小时各模型用量" in r["hour9Table"]
    assert 'data-scope-action="day"' in r["hour9Table"] and "返回当日" in r["hour9Table"]
    assert "range-only-model" not in r["hour9Table"]
    assert 'data-model="gpt-6.2-sol"' in r["hour9Table"]
    assert 'data-model="其他"' in r["hour9Table"]
    assert ">0.30 M</td>" in r["hour9Table"]
    assert ">0.20 M</td>" in r["hour9Table"]
    assert '<td class="num col-cost">—</td>' in r["hour9Table"]

    # Switching to hour 21 replaces the rows with hour 21 only.
    assert r["hour21Sel"] == 21
    assert 'data-selected-idx="21"' in r["hour21Chart"]
    assert "2026-12-19 21:00" in r["hour21Table"]
    assert ">1.50 M</td>" in r["hour21Table"]
    assert 'data-model="其他"' not in r["hour21Table"]

    # Clicking the selected hour again clears back to the day aggregate.
    assert r["clearedSel"] is None
    assert "usage-hourly-selected-col" not in r["clearedChart"]
    assert "2026-12-19 09:00" not in r["clearedTable"] and "2026-12-19 21:00" not in r["clearedTable"]
    assert "2026-12-19 周六" in r["clearedTable"]
    assert "其他" in r["clearedTable"]
    assert "range-only-model" not in r["clearedTable"]
    # Never calls the removed per-message event list endpoint.
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hour_scope_back_empty_hour_and_close_restore_table():
    fixture = make_scoped_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          // Hour 10 is empty in the fixture.
          element('usage-hourly-panel').listeners.click[0]({ target: __RECT10__ });
          const emptySel = selectedHour;
          const emptyTable = element('usage-table-container').innerHTML;
          // 返回当日 action clears the hour selection.
          selectHour(null);
          const afterBackSel = selectedHour;
          const afterBackTable = element('usage-table-container').innerHTML;
          // Select an hour again, then close the whole drill-down.
          element('usage-hourly-panel').listeners.click[0]({ target: __RECT9__ });
          closeUsageDrilldown();
          const afterClose = {
            date: selectedUsageDate,
            hour: selectedHour,
            hidden: element('usage-hourly-panel').hidden,
            table: element('usage-table-container').innerHTML,
          };
          return { emptySel, emptyTable, afterBackSel, afterBackTable, afterClose };
        })()""".replace("__RECT10__", _hour_rect(10)).replace("__RECT9__", _hour_rect(9)),
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": hourly},
    )
    r = out["result"]
    assert r["emptySel"] == 10
    assert "2026-12-19 10:00" in r["emptyTable"]
    assert "该小时暂无用量" in r["emptyTable"]
    assert "返回当日" in r["emptyTable"]
    assert "<tr data-model=" not in r["emptyTable"]

    assert r["afterBackSel"] is None
    assert "2026-12-19 周六" in r["afterBackTable"]
    assert "其他" in r["afterBackTable"]
    assert "2026-12-19 10:00" not in r["afterBackTable"]

    assert r["afterClose"]["date"] is None
    assert r["afterClose"]["hour"] is None
    assert r["afterClose"]["hidden"] is True
    assert "range-only-model" in r["afterClose"]["table"]
    assert "按总用量排序 · 悬停一行可在图中定位" in r["afterClose"]["table"]
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_legacy_day_scopes_table_to_day_aggregate():
    fixture = make_scoped_fixture()
    hourly = make_hourly_fixture(has_events=False, date="2026-12-18")
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-18');
          await new Promise(r => setTimeout(r, 5));
          return {
            table: element('usage-table-container').innerHTML,
            hour: selectedHour,
          };
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-18": hourly},
    )
    r = out["result"]
    assert r["hour"] is None
    assert "2026-12-18 周五" in r["table"]
    assert "仅显示该日各模型汇总" in r["table"]
    assert "gpt-6.2-sol" in r["table"]
    assert "range-only-model" not in r["table"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_auto_refresh_preserves_selected_hour_scope():
    fixture = make_scoped_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          element('usage-hourly-panel').listeners.click[0]({ target: __RECT9__ });
          const before = {
            hour: selectedHour,
            table: element('usage-table-container').innerHTML,
          };
          refreshUsageChart();
          await new Promise(r => setTimeout(r, 10));
          return {
            before,
            afterHour: selectedHour,
            afterTable: element('usage-table-container').innerHTML,
          };
        })()""".replace("__RECT9__", _hour_rect(9)),
        fixture=fixture,
        fetches={
            "/api/usage/timeseries?days=90": fixture,
            "/api/usage/hourly?date=2026-12-19": hourly,
        },
    )
    r = out["result"]
    assert r["before"]["hour"] == 9
    assert r["afterHour"] == 9
    assert "2026-12-19 09:00" in r["afterTable"]
    assert ">0.30 M</td>" in r["afterTable"]
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_tooltip_format_and_empty_hour():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectedUsageDate = '2026-12-19';
          openUsagePanelShell();
          usageHourlyState = fixtureHourly;
          renderUsageHourlyChart();
          showUsageHourlyTooltip(9, 400, 100);
          const h9 = element('usage-hourly-tooltip').innerHTML;
          showUsageHourlyTooltip(10, 400, 100);
          const h10 = element('usage-hourly-tooltip').innerHTML;
          return { h9, h10 };
        })()""".replace("fixtureHourly", json.dumps(hourly)),
        fixture=fixture,
    )
    r = out["result"]
    assert "<span>09:00</span>" in r["h9"]
    assert "总计 0.50 M" in r["h9"]
    assert "共 0.30 M" in r["h9"]
    assert "共 0.20 M" in r["h9"]
    assert "其他" in r["h9"]  # unknown model collapses into 其他 in the tooltip too
    assert "输入 0.25 M" in r["h9"]
    assert "10:00" in r["h10"] and "无用量" in r["h10"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_tooltip_and_error_escape_html():
    fixture = make_daily_fixture()
    hourly = {
        "date": "2026-12-19",
        "has_events": True,
        "event_count": 1,
        "hours": [{
            "hour": 9,
            "total": 100,
            "models": [{
                "label": "<script>alert(1)</script>",
                "raw_ids": ["x"],
                "input_tokens": 60, "output_tokens": 40,
                "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
                "total": 100,
            }],
        }],
    }
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectedUsageDate = '2026-12-19';
          openUsagePanelShell();
          lastUsageModels = [];
          usageHourlyState = fixtureHourly;
          renderUsageHourlyChart();
          showUsageHourlyTooltip(9, 400, 100);
          const tip = element('usage-hourly-tooltip').innerHTML;
          usageHourlyError = '<img src=x onerror=alert(1)>';
          renderUsageHourlyChart();
          const err = element('usage-hourly-chart-container').innerHTML;
          return { tip, err };
        })()""".replace("fixtureHourly", json.dumps(hourly)),
        fixture=fixture,
    )
    r = out["result"]
    assert "<script>" not in r["tip"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r["tip"]
    assert "<img" not in r["err"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in r["err"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_fetch_includes_excluded_sources_and_never_requests_events():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    hourly_url = "/api/usage/hourly?date=2026-12-19&exclude_source_id=m1&exclude_source_id=m3"
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          excludedUsageSources.add('m3');
          excludedUsageSources.add('m1');
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return {
            chartHtml: element('usage-hourly-chart-container').innerHTML,
            panelHtml: element('usage-hourly-panel').innerHTML,
          };
        })()""",
        fixture=fixture,
        fetches={hourly_url: hourly},
    )
    r = out["result"]
    urls = [c["url"] for c in out["fetchCalls"]]
    assert hourly_url in urls
    assert not any("/api/usage/events" in u for u in urls)
    assert 'id="usage-hourly-svg"' in r["chartHtml"]
    assert "usage-events-section" not in r["panelHtml"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_auto_refresh_keeps_drilldown_fresh_without_duplicate_listeners():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          const hourlyBefore = fetchCalls.filter(c => c.url.startsWith('/api/usage/hourly')).length;
          refreshUsageChart();
          refreshUsageChart();
          await new Promise(r => setTimeout(r, 10));
          const hourlyAfter = fetchCalls.filter(c => c.url.startsWith('/api/usage/hourly')).length;
          return {
            hourlyBefore, hourlyAfter,
            eventsCalls: fetchCalls.filter(c => c.url.startsWith('/api/usage/events')).length,
            panelClickListeners: (element('usage-hourly-panel').listeners.click || []).length,
            panelMoveListeners: (element('usage-hourly-panel').listeners.mousemove || []).length,
            selected: selectedUsageDate,
            chartHtml: element('usage-hourly-chart-container').innerHTML,
          };
        })()""",
        fixture=fixture,
        fetches={
            "/api/usage/timeseries?days=90": fixture,
            "/api/usage/hourly?date=2026-12-19": hourly,
        },
    )
    r = out["result"]
    assert r["hourlyBefore"] == 1
    assert r["hourlyAfter"] >= r["hourlyBefore"] + 1
    assert r["eventsCalls"] == 0
    # Listeners were bound once on the persistent panel, not per refresh
    assert r["panelClickListeners"] == 1
    assert r["panelMoveListeners"] == 1
    assert r["selected"] == "2026-12-19"
    assert 'id="usage-hourly-svg"' in r["chartHtml"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_error_state_renders_message():
    fixture = make_daily_fixture()
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-hourly-chart-container').innerHTML;
        })()""",
        fixture=fixture,
        fetches={"/api/usage/hourly?date=2026-12-19": {"__status": 500}},
    )
    assert "加载失败：HTTP 500" in out["result"]
    assert not any("/api/usage/events" in c["url"] for c in out["fetchCalls"])


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_chart_model_without_daily_data_ranks_and_collapses_other():
    out = run_drilldown_js("""(() => {
      lastUsageModels = [];
      const data = { date: '2026-12-19', has_events: true, event_count: 1, hours: [
        { hour: 1, total: 30, models: [
          { label: 'a', raw_ids: ['a'], input_tokens: 30, output_tokens: 0, total: 30 },
          { label: 'b', raw_ids: ['b'], input_tokens: 20, output_tokens: 0, total: 20 },
        ] },
      ] };
      const m = buildUsageHourlyChartModel(data);
      return { segs: m.segments, col1: m.columns[1].models, cols: m.columns.length };
    })()""")["result"]
    assert out["cols"] == 24
    assert out["segs"] == [
        {"label": "a", "color": "#1b58b0"},
        {"label": "b", "color": "#c94b10"},
    ]
    assert [m["label"] for m in out["col1"]] == ["a", "b"]
