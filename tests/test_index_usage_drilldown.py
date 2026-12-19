"""Node-driven tests for the usage-tab custom range, hourly drill-down and
per-message event list in ai_plan_insight/index.html.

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
            {"label": "gpt-6.2-sol", "color": "#008300", "grand_total": 3_000_000, "share_pct": 66.7},
            {"label": "其他", "color": "#a09c92", "grand_total": 1_500_000, "share_pct": 33.3},
        ],
        "all_models": [],
        "sources": [
            {"source_id": "m1", "label": "MacBook"},
            {"source_id": "m2", "label": None},
        ],
    }


def make_hourly_fixture(has_events=True):
    if not has_events:
        return {"date": "2026-12-18", "has_events": False, "event_count": 0, "hours": [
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
    return {"date": "2026-12-19", "has_events": True, "event_count": 3, "hours": hours}


def make_events_fixture(total=3, offset=0, limit=50):
    events = [
        {
            "event_key": "e0", "ts_ms": 0, "time": "2026-12-19T00:00:00+08:00",
            "client": "claude", "model_id": "gpt-6.2-sol", "label": "GPT-6.2 <Sol>",
            "source_id": "m1", "provider_id": "openai", "session_id": "s1",
            "input_tokens": 10_000_000, "output_tokens": 5_000_000, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "reasoning_tokens": 0, "total": 15_000_000,
            "message_count": 2, "cost_usd": 0.25,
        },
        {
            "event_key": "e1", "ts_ms": 1797650000000,
            "time": "2026-12-19T09:15:30+08:00",
            "client": "claude & \"code\"", "model_id": "mystery-raw", "label": "其他",
            "source_id": "m2", "provider_id": None, "session_id": None,
            "input_tokens": 1_000_000, "output_tokens": 0, "cache_read_tokens": 500_000,
            "cache_write_tokens": 0, "reasoning_tokens": 0, "total": 1_500_000,
            "message_count": 1, "cost_usd": 0.004,
        },
        {
            "event_key": "e2", "ts_ms": 1797650001000,
            "time": "2026-12-19T09:15:31+08:00",
            "client": "", "model_id": "gpt-6.2-sol", "label": "gpt-6.2-sol",
            "source_id": "unknown-src", "provider_id": None, "session_id": None,
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "reasoning_tokens": 0, "total": 0,
            "message_count": 0, "cost_usd": None,
        },
    ]
    return {"date": "2026-12-19", "total": total, "limit": limit, "offset": offset,
            "events": events if offset == 0 else [events[1]]}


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
    assert "逐条记录" in h
    assert "该时段没有逐条记录" in h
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
    events_url = "/api/usage/events?date=2026-12-19&limit=50&offset=0"
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return {
            hidden: element('usage-hourly-panel').hidden,
            chartHtml: element('usage-hourly-chart-container').innerHTML,
            eventsHtml: element('usage-events-section').innerHTML,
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
        fetches={url: hourly, events_url: make_events_fixture()},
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
        {"label": "gpt-6.2-sol", "color": "#008300"},
        {"label": "其他", "color": "#a09c92"},
    ]
    assert [m["label"] for m in r["model"]["col9"]] == ["gpt-6.2-sol", "其他"]
    assert {m["label"] for m in r["model"]["col9"]} == {"gpt-6.2-sol", "其他"}
    # hourly bars carry data-model and the series token; 其他 merges into one band
    assert 'data-model="gpt-6.2-sol"' in chart
    assert 'data-model="其他"' in chart
    assert 'style="--seg:var(--series-6)"' in chart  # #008300 -> series-6
    assert 'style="--seg:var(--series-other)"' in chart
    # summary: hourly sum 160 + 2,000,000 vs daily total 2,500,000 -> diff note
    assert "小时合计 2.00 M" in chart
    assert "当日总计 2.50 M" in chart
    assert "差额 0.50 M" in chart
    assert "来自仅有日汇总的设备（无小时明细）" in chart
    # events section rendered from the events fetch
    assert "逐条记录" in r["eventsHtml"]
    assert "第 1-3 条，共 3 条" in r["eventsHtml"]
    # selected column highlighted in the daily chart
    assert 'class="usage-selected-col"' in r["dailyHtml"]
    assert any(c["url"] == url for c in out["fetchCalls"])
    assert any(c["url"] == events_url for c in out["fetchCalls"])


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
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    panel = out["result"]
    assert "2026-12-19" in panel
    assert "周六" in panel
    assert "每小时用量" in panel
    assert "usage-hourly-close" in panel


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
            eventsHtml: element('usage-events-section').innerHTML,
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
    assert r["eventsHtml"] == ""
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
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    html = out["result"]
    assert "小时合计 0.50 M" in html
    assert "当日总计" not in html
    assert "差额" not in html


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
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    r = out["result"]
    assert r["opened"] == {"date": "2026-12-19", "hidden": False}
    assert r["closed"] == {"date": None, "hidden": True, "html": ""}
    assert "usage-selected-col" not in r["dailyHtml"]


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
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    r = out["result"]
    assert r["afterRerender"] == {"date": "2026-12-19", "hidden": False}
    assert r["afterClose"] == {"date": None, "hidden": True}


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
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    assert out["result"] == {"date": None, "hidden": True}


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


# ── event list ────────────────────────────────────────────────


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_event_rows_rendering_and_formatting():
    fixture = make_daily_fixture()
    events = make_events_fixture()
    out = run_drilldown_js(
        """(() => {
          renderUsageChart(fixture);
          return renderUsageEventRows(fixtureEvents);
        })()""".replace("fixtureEvents", json.dumps(events["events"])),
        fixture=fixture,
    )
    html = out["result"]
    rows = re.findall(r"<tr>([\s\S]*?)</tr>", html)
    assert len(rows) == 3

    # ts_ms == 0 -> em dash time; source_id mapped to label; cost formatted; escaped
    r0 = rows[0]
    assert '<td class="col-left usage-event-time">—</td>' in r0
    assert ">MacBook</td>" in r0
    assert ">claude</td>" in r0
    assert 'title="gpt-6.2-sol">GPT-6.2 &lt;Sol&gt;</td>' in r0
    assert ">$0.25</td>" in r0
    assert ">2</td>" in r0
    assert ">15.00 M</td>" in r0  # total column
    assert ">10.00 M</td>" in r0 and ">5.00 M</td>" in r0

    # real timestamp -> HH:MM:SS sliced from `time`; unlabeled source falls back
    r1 = rows[1]
    assert '<td class="col-left usage-event-time">09:15:30</td>' in r1
    assert 'title="m2">m2</td>' in r1
    assert "claude &amp; &quot;code&quot;" in r1
    assert '<td class="col-left col-event-model" title="mystery-raw">其他</td>' in r1
    assert "&lt;$0.01" in r1  # formatUsd escaped
    assert ">0.50 M</td>" in r1  # cache read
    assert ">1.50 M</td>" in r1  # total
    assert ">$0.25</td>" not in r1

    # null cost -> dash; empty client -> dash; unknown source_id shown raw
    r2 = rows[2]
    assert '<td class="col-left usage-event-time">09:15:31</td>' in r2
    assert 'title="unknown-src">unknown-src</td>' in r2
    assert ">—</td>" in r2  # client dash
    assert r2.count(">—</td>") == 2  # client + cost_usd null
    assert ">0</td>" in r2  # message_count


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_event_row_escaping_blocks_html_injection():
    ev = [{
        "event_key": "x", "ts_ms": 0, "time": "2026-12-19T00:00:00+08:00",
        "client": "<img src=x onerror=alert(1)>", "model_id": "m\" onmouseover=\"x",
        "label": "<script>alert(1)</script>", "source_id": "s",
        "input_tokens": 1, "output_tokens": 0, "total": 1,
        "message_count": 1, "cost_usd": None,
    }]
    html = run_drilldown_js(
        "renderUsageEventRows(fixtureEvents)".replace("fixtureEvents", json.dumps(ev))
    )["result"]
    assert "<script>" not in html
    assert "<img" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html
    assert 'title="m&quot; onmouseover=&quot;x"' in html


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_usage_events_page_bounds_math():
    out = run_drilldown_js("""(() => ({
      empty: usageEventsPageBounds(0, 0),
      first: usageEventsPageBounds(120, 0),
      middle: usageEventsPageBounds(120, 1),
      last: usageEventsPageBounds(120, 2),
      partial: usageEventsPageBounds(51, 1),
      exact: usageEventsPageBounds(50, 0),
      clampedOver: usageEventsPageBounds(120, 99),
      clampedUnder: usageEventsPageBounds(120, -3),
    }))()""")["result"]
    assert out["empty"] == {
        "pageSize": 50, "total": 0, "totalPages": 1, "page": 0, "start": 0, "end": 0,
        "hasPrev": False, "hasNext": False,
    }
    assert out["first"]["start"] == 1 and out["first"]["end"] == 50
    assert out["first"]["hasPrev"] is False and out["first"]["hasNext"] is True
    assert out["middle"]["start"] == 51 and out["middle"]["end"] == 100
    assert out["middle"]["hasPrev"] is True and out["middle"]["hasNext"] is True
    assert out["last"]["start"] == 101 and out["last"]["end"] == 120
    assert out["last"]["hasPrev"] is True and out["last"]["hasNext"] is False
    assert out["partial"]["start"] == 51 and out["partial"]["end"] == 51
    assert out["partial"]["hasNext"] is False
    assert out["exact"]["totalPages"] == 1 and out["exact"]["end"] == 50
    assert out["clampedOver"]["page"] == 2 and out["clampedOver"]["start"] == 101
    assert out["clampedUnder"]["page"] == 0


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_event_list_pagination_and_hour_filter_fetches():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    fetches = {
        "/api/usage/hourly?date=2026-12-19": hourly,
        "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(total=120, offset=0),
        "/api/usage/events?date=2026-12-19&limit=50&offset=50": make_events_fixture(total=120, offset=50),
        "/api/usage/events?date=2026-12-19&limit=50&offset=0&hour=9": make_events_fixture(total=1, offset=0),
        "/api/usage/events?date=2026-12-19&limit=50&offset=0&exclude_source_id=m2": make_events_fixture(total=2, offset=0),
    }
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          excludedUsageSources.add('m2'); // exercises exclude pass-through only when refreshed
          excludedUsageSources.clear();
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          const first = element('usage-events-section').innerHTML;
          // click next via delegated handler
          const nextBtn = { disabled: false, getAttribute(n) { return n === 'data-events-page' ? 'next' : null; },
            closest(sel) { return sel === '.usage-events-page-btn' ? this : null; } };
          element('usage-hourly-panel').listeners.click[0]({ target: nextBtn });
          await new Promise(r => setTimeout(r, 5));
          const second = element('usage-events-section').innerHTML;
          // select hour 9 (click on hourly hover rect idx 9)
          selectUsageHour(9);
          await new Promise(r => setTimeout(r, 5));
          const hourFiltered = element('usage-events-section').innerHTML;
          // selecting the same hour again clears it, back to page 0
          selectUsageHour(9);
          await new Promise(r => setTimeout(r, 5));
          const cleared = element('usage-events-section').innerHTML;
          return { first, second, hourFiltered, cleared, hour: selectedUsageHour, page: usageEventsPage };
        })()""",
        fixture=fixture,
        fetches=fetches,
    )
    r = out["result"]
    assert "第 1-50 条，共 120 条" in r["first"]
    assert 'data-events-page="prev" disabled' in r["first"]
    assert ">1 / 3<" in r["first"]
    assert "第 51-100 条，共 120 条" in r["second"]
    assert ">2 / 3<" in r["second"]
    assert len(re.findall(r"<tr>", r["second"])) == 2  # header row + one fixture row
    assert "09:00 时段 · 显示全天" in r["hourFiltered"]
    assert r["hour"] is None
    assert r["page"] == 0
    assert "09:00 时段 · 显示全天" not in r["cleared"]
    assert "第 1-50 条，共 120 条" in r["cleared"]
    urls = [c["url"] for c in out["fetchCalls"]]
    assert "/api/usage/events?date=2026-12-19&limit=50&offset=0" in urls
    assert "/api/usage/events?date=2026-12-19&limit=50&offset=50" in urls
    assert "/api/usage/events?date=2026-12-19&limit=50&offset=0&hour=9" in urls
    assert urls.count("/api/usage/events?date=2026-12-19&limit=50&offset=0") >= 2


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_event_list_resets_page_on_hour_change_and_empty_state():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectedUsageDate = '2026-12-19';
          openUsagePanelShell();
          usageHourlyState = fixtureHourly;
          usageEventsPage = 2;
          selectUsageHour(0);
          await new Promise(r => setTimeout(r, 5));
          return { page: usageEventsPage, html: element('usage-events-section').innerHTML, hour: selectedUsageHour };
        })()""".replace("fixtureHourly", json.dumps(hourly)),
        fixture=fixture,
        fetches={"/api/usage/events?date=2026-12-19&limit=50&offset=0&hour=0": {
            "date": "2026-12-19", "total": 0, "limit": 50, "offset": 0, "events": [],
        }},
    )
    r = out["result"]
    assert r["page"] == 0
    assert r["hour"] == 0
    assert "00:00 时段 · 显示全天" in r["html"]
    assert "该时段没有逐条记录" in r["html"]


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_closing_day_clears_hour_selection_and_pagination():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          selectedUsageHour = 9;
          usageEventsPage = 1;
          closeUsageDrilldown();
          return { date: selectedUsageDate, hour: selectedUsageHour, page: usageEventsPage,
                   hidden: element('usage-hourly-panel').hidden };
        })()""",
        fixture=fixture,
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    assert out["result"] == {"date": None, "hour": None, "page": 0, "hidden": True}


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_hourly_and_events_fetches_include_excluded_sources():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    hourly_url = "/api/usage/hourly?date=2026-12-19&exclude_source_id=m1&exclude_source_id=m3"
    events_url = "/api/usage/events?date=2026-12-19&limit=50&offset=0&exclude_source_id=m1&exclude_source_id=m3"
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          excludedUsageSources.add('m3');
          excludedUsageSources.add('m1');
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-events-section').innerHTML;
        })()""",
        fixture=fixture,
        fetches={hourly_url: hourly, events_url: make_events_fixture()},
    )
    urls = [c["url"] for c in out["fetchCalls"]]
    assert hourly_url in urls
    assert events_url in urls
    assert "逐条记录" in out["result"]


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
          const eventsBefore = fetchCalls.filter(c => c.url.startsWith('/api/usage/events')).length;
          refreshUsageChart();
          refreshUsageChart();
          await new Promise(r => setTimeout(r, 10));
          const hourlyAfter = fetchCalls.filter(c => c.url.startsWith('/api/usage/hourly')).length;
          const eventsAfter = fetchCalls.filter(c => c.url.startsWith('/api/usage/events')).length;
          return {
            hourlyBefore, eventsBefore, hourlyAfter, eventsAfter,
            panelClickListeners: (element('usage-hourly-panel').listeners.click || []).length,
            panelMoveListeners: (element('usage-hourly-panel').listeners.mousemove || []).length,
            selected: selectedUsageDate,
          };
        })()""",
        fixture=fixture,
        fetches={
            "/api/usage/timeseries?days=90": fixture,
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": make_events_fixture(),
        },
    )
    r = out["result"]
    assert r["hourlyAfter"] >= r["hourlyBefore"] + 1
    assert r["eventsAfter"] >= r["eventsBefore"] + 1
    # Listeners were bound once on the persistent panel, not per refresh
    assert r["panelClickListeners"] == 1
    assert r["panelMoveListeners"] == 1
    assert r["selected"] == "2026-12-19"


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


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_events_error_state_renders_message():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-events-section').innerHTML;
        })()""",
        fixture=fixture,
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": {"__status": 503},
        },
    )
    html = out["result"]
    assert "逐条记录" in html
    assert "加载失败：HTTP 503" in html


@pytest.mark.skipif(NODE is None, reason="Node.js is needed for dashboard JS tests")
def test_events_empty_state_renders_message():
    fixture = make_daily_fixture()
    hourly = make_hourly_fixture(has_events=True)
    out = run_drilldown_js(
        """(async () => {
          renderUsageChart(fixture);
          selectUsageDay('2026-12-19');
          await new Promise(r => setTimeout(r, 5));
          return element('usage-events-section').innerHTML;
        })()""",
        fixture=fixture,
        fetches={
            "/api/usage/hourly?date=2026-12-19": hourly,
            "/api/usage/events?date=2026-12-19&limit=50&offset=0": {
                "date": "2026-12-19", "total": 0, "limit": 50, "offset": 0, "events": [],
            },
        },
    )
    assert "该时段没有逐条记录" in out["result"]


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
        {"label": "a", "color": "#2a78d6"},
        {"label": "b", "color": "#eb6834"},
    ]
    assert [m["label"] for m in out["col1"]] == ["a", "b"]
