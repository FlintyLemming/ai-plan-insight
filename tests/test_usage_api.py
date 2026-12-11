import sqlite3

import pytest
from ai_plan_insight.api_schemas import UsagePoint, UsageReportRequest


def test_usage_point_accepts_valid_date_and_nonnegative_tokens():
    p = UsagePoint(date="2026-07-02", model_id="glm-5.2", input_tokens=10, output_tokens=0)
    assert p.input_tokens == 10


def test_usage_point_rejects_negative_input_tokens():
    with pytest.raises(Exception):
        UsagePoint(date="2026-07-02", model_id="glm-5.2", input_tokens=-1, output_tokens=0)


def test_usage_point_rejects_negative_output_tokens():
    with pytest.raises(Exception):
        UsagePoint(date="2026-07-02", model_id="glm-5.2", input_tokens=0, output_tokens=-5)


@pytest.mark.parametrize("bad_date", ["2026/07/02", "2026-7-2", "26-07-02", "not-a-date"])
def test_usage_point_rejects_bad_date_format(bad_date):
    with pytest.raises(Exception):
        UsagePoint(date=bad_date, model_id="glm-5.2", input_tokens=0, output_tokens=0)


def test_report_request_defaults_optional_fields():
    r = UsageReportRequest(source_id="m1")
    assert r.points == []


import pytest
from datetime import datetime, timedelta
from fastapi.testclient import TestClient

from ai_plan_insight import usage_store, web
from ai_plan_insight.usage_store import UTC8

TODAY = datetime.now(UTC8).date().isoformat()
YESTERDAY = (datetime.now(UTC8).date() - timedelta(days=1)).isoformat()


@pytest.fixture
def usage_db(tmp_path, monkeypatch):
    """Point web at a temp DB with an initialized, empty config."""
    from config_fixtures import seed_config
    from ai_plan_insight.config_service import ConfigService

    db = seed_config(tmp_path / "usage.db")
    monkeypatch.setattr(web, "_usage_db_path", db)
    monkeypatch.setattr(web, "_config_path", str(tmp_path / "config.json"))
    monkeypatch.setattr(web, "_config_service", ConfigService(db))
    return db


def test_report_upserts_points_and_returns_count(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={
        "source_id": "macbook-flinty",
        "points": [
            {"date": TODAY, "model_id": "glm-5.2", "input_tokens": 100, "output_tokens": 50},
            {"date": TODAY, "model_id": "claude-sonnet-4-5", "input_tokens": 80, "output_tokens": 30},
        ],
    })
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "upserted": 2, "dropped": 0}


def test_legacy_report_label_is_ignored(usage_db):
    client = TestClient(web.app)
    report = {"source_id": "m1", "source_label": "Old agent label", "points": []}
    assert client.post("/api/usage/report", json=report).status_code == 200
    conn = sqlite3.connect(usage_db)
    assert usage_store.list_usage_sources(conn)[0]["label"] is None
    usage_store.set_source_label(conn, "m1", "Office")
    conn.commit()

    assert client.post("/api/usage/report", json=report).status_code == 200
    assert usage_store.list_usage_sources(conn)[0]["label"] == "Office"
    conn.close()


def test_report_freezes_days_before_reported_at(usage_db):
    client = TestClient(web.app)
    first = client.post("/api/usage/report", json={
        "source_id": "m1",
        "reported_at": TODAY,
        "points": [{"date": YESTERDAY, "model_id": "glm-5.2",
                    "input_tokens": 100, "output_tokens": 0}],
    })
    assert first.json() == {"ok": True, "upserted": 1, "dropped": 0}
    # corrupted local history tries to rewrite yesterday
    second = client.post("/api/usage/report", json={
        "source_id": "m1",
        "reported_at": TODAY,
        "points": [{"date": YESTERDAY, "model_id": "glm-5.2",
                    "input_tokens": 1, "output_tokens": 0}],
    })
    assert second.json() == {"ok": True, "upserted": 0, "dropped": 1}
    import sqlite3
    rows = usage_store.query_timeseries(sqlite3.connect(usage_db), 7, {})
    assert rows[0].input_tokens == 100


def test_report_bad_reported_at_returns_422(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={
        "source_id": "m1", "reported_at": "2026/07/02", "points": [],
    })
    assert resp.status_code == 422


def test_report_missing_source_id_returns_400(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={"points": []})
    assert resp.status_code == 400


def test_report_empty_source_id_returns_400(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={"source_id": "", "points": []})
    assert resp.status_code == 400


def test_report_malformed_body_returns_422(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": "2026/07/02", "model_id": "x", "input_tokens": 1, "output_tokens": 1}],
    })
    assert resp.status_code == 422


def test_report_repost_overwrites_without_double_count(usage_db):
    client = TestClient(web.app)
    payload = {
        "source_id": "m1",
        "points": [{"date": TODAY, "model_id": "glm-5.2", "input_tokens": 100, "output_tokens": 50}],
    }
    client.post("/api/usage/report", json=payload)
    client.post("/api/usage/report", json=payload)  # same data again
    import sqlite3
    rows = usage_store.query_timeseries(sqlite3.connect(usage_db), 7, {})
    assert len(rows) == 1 and rows[0].total == 150


def _seed_two_sources(client):
    """Two sources, one model, same day -> should SUM."""
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": TODAY, "model_id": "glm-5.2", "input_tokens": 1000, "output_tokens": 500},
        ],
    })
    client.post("/api/usage/report", json={
        "source_id": "m2", "points": [
            {"date": TODAY, "model_id": "glm-5.2", "input_tokens": 2000, "output_tokens": 1000},
        ],
    })


def test_timeseries_default_range_is_90(usage_db, monkeypatch):
    _seed_two_sources(TestClient(web.app))

    resp = TestClient(web.app).get("/api/usage/timeseries")
    body = resp.json()
    assert body["range_days"] == 90
    assert body["generated_at"]  # non-empty


def test_timeseries_invalid_days_falls_back_to_90(usage_db, monkeypatch):
    resp = TestClient(web.app).get("/api/usage/timeseries?days=5")
    assert resp.json()["range_days"] == 90


def test_timeseries_aggregates_across_sources_and_applies_alias(usage_db, monkeypatch, tmp_path):
    from contextlib import closing

    from ai_plan_insight import config_store
    from ai_plan_insight.config_service import ConfigService

    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_aliases(conn, {"GLM 5.2": ["glm-5.2"]})
    monkeypatch.setattr(web, "_config_service", ConfigService(usage_db))
    _seed_two_sources(TestClient(web.app))

    resp = TestClient(web.app).get("/api/usage/timeseries?days=7")
    body = resp.json()
    assert len(body["days"]) == 7  # whole range, empty days included
    day = body["days"][-1]
    assert day["date"] == TODAY
    assert len(day["models"]) == 1
    m = day["models"][0]
    assert m["label"] == "GLM 5.2"
    assert m["raw_ids"] == ["glm-5.2"]
    assert m["input_tokens"] == 3000
    assert m["output_tokens"] == 1500
    assert m["total"] == 4500
    # summary
    assert len(body["models"]) == 1
    assert body["models"][0]["label"] == "GLM 5.2"
    assert body["models"][0]["grand_total"] == 4500
    assert body["models"][0]["share_pct"] == 100.0
    assert body["models"][0]["color"]


def test_timeseries_lists_devices_with_usage_in_the_selected_range(usage_db):
    from contextlib import closing

    client = TestClient(web.app)
    _seed_two_sources(client)
    legacy_source = "旧设备, 备用&测试"
    today = datetime.now(UTC8).date()
    old_date = (today - timedelta(days=29)).isoformat()
    future_date = (today + timedelta(days=1)).isoformat()
    with closing(sqlite3.connect(usage_db)) as conn, conn:
        usage_store.set_source_label(conn, "m2", "工作电脑")
        usage_store.hide_source(conn, "m2", datetime.now(UTC8).isoformat())
        conn.execute("INSERT INTO source (source_id) VALUES (?)", ("subscription-stub",))
        usage_store.upsert_points(conn, "no-points", [])
        usage_store.upsert_points(conn, "zero-only", [
            {"date": TODAY, "model_id": "zero-model", "input_tokens": 0, "output_tokens": 0},
        ])
        usage_store.upsert_points(conn, "future-only", [
            {"date": future_date, "model_id": "glm-5.2", "input_tokens": 100, "output_tokens": 0},
        ])
        conn.execute(
            "INSERT INTO usage_point "
            "(date, source_id, model_id, input_tokens, output_tokens, reasoning_tokens, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (old_date, legacy_source, "glm-5.2", 0, 0, 75, old_date),
        )

    resp = client.get("/api/usage/timeseries", params={"days": 7})
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["days"]) == 7
    assert body["days"][-1]["date"] == TODAY
    assert body["all_models"][0]["grand_total"] == 4500
    recent_sources = [
        {"source_id": "m1", "label": None},
        {"source_id": "m2", "label": "工作电脑"},
    ]
    assert body["sources"] == recent_sources

    resp = client.get("/api/usage/timeseries", params={"days": 30})
    body = resp.json()
    sources = [*recent_sources, {"source_id": legacy_source, "label": None}]
    assert body["sources"] == sources
    assert body["days"][0]["date"] == old_date
    assert body["all_models"][0]["grand_total"] == 4575

    resp = client.get("/api/usage/timeseries", params={"days": 90})
    assert resp.json()["sources"] == sources

    resp = client.get(
        "/api/usage/timeseries",
        params={"days": 30, "exclude_source_id": ["m2", legacy_source]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["sources"] == sources
    assert body["days"][-1]["models"][0]["total"] == 1500
    assert body["models"][0]["grand_total"] == 1500
    assert body["all_models"][0]["grand_total"] == 1500

    resp = client.get(
        "/api/usage/timeseries",
        params={"days": 30, "exclude_source_id": ["m1", "m2", legacy_source]},
    )
    body = resp.json()
    assert body["sources"] == sources
    assert body["days"] == body["models"] == body["all_models"] == []


def test_timeseries_unknown_model_kept_as_own_label(usage_db, monkeypatch):
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": TODAY, "model_id": "brand-new-model", "input_tokens": 10, "output_tokens": 5},
        ],
    })
    body = client.get("/api/usage/timeseries?days=7").json()
    labels = {m["label"] for m in body["models"]}
    assert "brand-new-model" in labels  # unknown -> own label, renders fine


def test_timeseries_fills_days_without_usage(usage_db, monkeypatch):
    """A day with no rows keeps its slot (empty models) so the bar chart
    still shows it on the x-axis."""
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": TODAY, "model_id": "glm-5.2",
                    "input_tokens": 100, "output_tokens": 50}],
    })

    body = client.get("/api/usage/timeseries?days=7").json()
    dates = [d["date"] for d in body["days"]]
    expected = [
        (datetime.now(UTC8).date() - timedelta(days=i)).isoformat()
        for i in reversed(range(7))
    ]
    assert dates == expected
    by_date = {d["date"]: d for d in body["days"]}
    assert by_date[YESTERDAY]["models"] == []
    assert by_date[TODAY]["models"][0]["total"] == 150


def test_timeseries_empty_returns_empty_days(monkeypatch, usage_db):
    body = TestClient(web.app).get("/api/usage/timeseries?days=7").json()
    assert body["days"] == []
    assert body["models"] == []


def test_timeseries_all_models_carries_input_output_and_is_not_collapsed(usage_db, monkeypatch):
    """`all_models` keeps every model separate (no top-8 + 其他 rollup)
    and reports input/output token totals for each."""
    client = TestClient(web.app)
    # one full-day snapshot, as the agent sends it (a repeat post for the same
    # date replaces the whole day, so models must arrive together)
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": TODAY, "model_id": f"model-{i}",
                    "input_tokens": 100 * (i + 1), "output_tokens": 50 * (i + 1)}
                   for i in range(10)],
    })

    body = client.get("/api/usage/timeseries?days=7").json()
    assert "all_models" in body
    all_models = body["all_models"]
    assert len(all_models) == 10  # none collapsed into 其他
    labels = {m["label"] for m in all_models}
    assert "其他" not in labels
    # input/output reported per model
    by_label = {m["label"]: m for m in all_models}
    m0 = by_label["model-0"]
    assert m0["input_tokens"] == 100
    assert m0["output_tokens"] == 50
    assert m0["grand_total"] == 150
    assert m0["share_pct"] >= 0
    # chart `models` still collapses (<= 8 + 其他), so it's smaller than all_models
    assert len(body["models"]) <= 9
    assert len(body["models"]) < len(all_models)


def test_timeseries_models_summary_includes_input_output(usage_db, monkeypatch):
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": TODAY, "model_id": "glm-5.2", "input_tokens": 300, "output_tokens": 120}],
    })
    body = client.get("/api/usage/timeseries?days=7").json()
    m = body["models"][0]
    assert m["input_tokens"] == 300
    assert m["output_tokens"] == 120


def test_report_accepts_token_breakdown_and_timeseries_surfaces_it(usage_db, monkeypatch):
    """The five token categories round-trip end-to-end through report -> timeseries."""
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{
            "date": TODAY, "model_id": "glm-5.2",
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 80, "cache_write_tokens": 20, "reasoning_tokens": 5,
        }],
    })
    assert resp.status_code == 200
    body = client.get("/api/usage/timeseries?days=7").json()
    m = body["days"][-1]["models"][0]  # today — last day of the range
    assert m["cache_read_tokens"] == 80
    assert m["cache_write_tokens"] == 20
    assert m["reasoning_tokens"] == 5
    assert m["total"] == 255  # input+output+cache_read+cache_write+reasoning
    summary = body["models"][0]
    assert summary["cache_read_tokens"] == 80
    assert summary["grand_total"] == 255


def test_report_legacy_payload_without_cache_still_accepted(usage_db, monkeypatch):
    """An older reporter sending only input/output must keep working (back-compat)."""
    client = TestClient(web.app)
    resp = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": TODAY, "model_id": "glm-5.2",
                    "input_tokens": 100, "output_tokens": 50}],
    })
    assert resp.status_code == 200
    body = client.get("/api/usage/timeseries?days=7").json()
    m = body["days"][-1]["models"][0]  # today — last day of the range
    assert m["cache_read_tokens"] == 0
    assert m["total"] == 150




# ── USD cost (等额价值) ───────────────────────────────────────

from ai_plan_insight.pricing import ModelPrice


class _StubPricing:
    """Test double for web._pricing_service (no network, deterministic)."""

    def __init__(self, table):
        self._table = table

    async def ensure_ready(self, timeout=5.0):
        pass

    def price_for(self, raw_id):
        return self._table.get(raw_id)


def test_timeseries_costs_sum_per_raw_id_across_alias(usage_db, monkeypatch, tmp_path):
    """Merged labels price each raw id at its OWN rate, then sum."""
    from contextlib import closing

    from ai_plan_insight import config_store
    from ai_plan_insight.config_service import ConfigService

    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_aliases(conn, {"GLM 5.2": ["glm-5.2", "z-ai/glm-5.2"]})
    monkeypatch.setattr(web, "_config_service", ConfigService(usage_db))
    client = TestClient(web.app)
    client.post("/api/usage/report", json={"source_id": "m1", "points": [
        {"date": TODAY, "model_id": "glm-5.2", "input_tokens": 1_000_000, "output_tokens": 0}]})
    client.post("/api/usage/report", json={"source_id": "m2", "points": [
        {"date": TODAY, "model_id": "z-ai/glm-5.2", "input_tokens": 0, "output_tokens": 1_000_000}]})
    monkeypatch.setattr(web, "_pricing_service", _StubPricing({
        "glm-5.2": ModelPrice(input=1.0 / 1e6, output=0.0),
        "z-ai/glm-5.2": ModelPrice(input=0.0, output=2.0 / 1e6),
    }))

    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["label"] == "GLM 5.2"
    # 1M input × $1/M (glm-5.2's price) + 1M output × $2/M (z-ai/glm-5.2's price)
    assert m["cost_usd"] == pytest.approx(3.0)
    assert m["cost_partial"] is False

    excluded = client.get("/api/usage/timeseries?days=7&exclude_source_id=m2").json()
    assert excluded["all_models"][0]["label"] == "GLM 5.2"
    assert excluded["all_models"][0]["cost_usd"] == pytest.approx(1.0)


def test_timeseries_cost_none_when_no_raw_id_priced(usage_db, monkeypatch):
    monkeypatch.setattr(web, "_pricing_service", _StubPricing({}))
    client = TestClient(web.app)
    _seed_two_sources(client)
    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["cost_usd"] is None
    assert m["cost_partial"] is True


def test_timeseries_cost_partial_when_some_raw_ids_unpriced(usage_db, monkeypatch):
    monkeypatch.setattr(web, "_pricing_service",
                        _StubPricing({"glm-5.2": ModelPrice(input=1.0 / 1e6, output=0.0)}))
    client = TestClient(web.app)
    client.post("/api/usage/report", json={"source_id": "m1", "points": [
        {"date": TODAY, "model_id": "glm-5.2", "input_tokens": 1_000_000, "output_tokens": 0},
        {"date": TODAY, "model_id": "kimi-for-coding", "input_tokens": 500_000, "output_tokens": 0}]})

    by_label = {
        m["label"]: m
        for m in client.get("/api/usage/timeseries?days=7").json()["all_models"]
    }
    assert by_label["glm-5.2"]["cost_usd"] == pytest.approx(1.0)
    assert by_label["glm-5.2"]["cost_partial"] is False
    assert by_label["kimi-for-coding"]["cost_usd"] is None
    assert by_label["kimi-for-coding"]["cost_partial"] is True


def test_timeseries_models_summary_carries_costs_too(usage_db, monkeypatch):
    """The top-8/其他 chart summary gets the same cost fields."""
    monkeypatch.setattr(web, "_pricing_service",
                        _StubPricing({"glm-5.2": ModelPrice(input=2.0 / 1e6, output=0.0)}))
    client = TestClient(web.app)
    _seed_two_sources(client)  # glm-5.2: 3000 input across two sources
    body = client.get("/api/usage/timeseries?days=7").json()
    m = next(x for x in body["models"] if x["label"] == "glm-5.2")
    assert m["cost_usd"] == pytest.approx(3000 * 2.0 / 1e6)
    assert m["cost_partial"] is False


def test_timeseries_costs_absent_when_pricing_service_none(usage_db, monkeypatch):
    monkeypatch.setattr(web, "_pricing_service", None)
    client = TestClient(web.app)
    _seed_two_sources(client)
    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["cost_usd"] is None
    assert m["cost_partial"] is False


def test_timeseries_prices_a_model_the_upstream_sources_do_not_know(
    usage_db, monkeypatch
):
    from contextlib import closing

    from ai_plan_insight import config_store

    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_prices(conn, {
            "cursor-grok-4.5-high": {"input": 2, "output": 6},
        })
    monkeypatch.setattr(web, "_pricing_service", _StubPricing({}))
    client = TestClient(web.app)
    client.post("/api/usage/report", json={"source_id": "m1", "points": [
        {"date": TODAY, "model_id": "cursor-grok-4.5-high",
         "input_tokens": 1_000_000, "output_tokens": 1_000_000}]})

    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["cost_usd"] == pytest.approx(8.0)  # 1M × $2/M + 1M × $6/M
    assert m["cost_partial"] is False


def test_timeseries_override_beats_the_upstream_price(usage_db, monkeypatch):
    from contextlib import closing

    from ai_plan_insight import config_store

    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_prices(conn, {"glm-5.2": {"input": 3, "output": 1}})
    monkeypatch.setattr(web, "_pricing_service",
                        _StubPricing({"glm-5.2": ModelPrice(input=99.0 / 1e6,
                                                            output=0.0)}))
    client = TestClient(web.app)
    client.post("/api/usage/report", json={"source_id": "m1", "points": [
        {"date": TODAY, "model_id": "glm-5.2",
         "input_tokens": 1_000_000, "output_tokens": 0}]})

    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["cost_usd"] == pytest.approx(3.0)


def test_timeseries_override_does_not_leak_to_other_model_ids(usage_db, monkeypatch):
    """Exact match only — a ":backend" variant is its own model."""
    from contextlib import closing

    from ai_plan_insight import config_store

    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_prices(conn, {"cursor-grok": {"input": 2, "output": 6}})
    monkeypatch.setattr(web, "_pricing_service", _StubPricing({}))
    client = TestClient(web.app)
    client.post("/api/usage/report", json={"source_id": "m1", "points": [
        {"date": TODAY, "model_id": "cursor-grok:fast",
         "input_tokens": 1_000_000, "output_tokens": 0}]})

    m = client.get("/api/usage/timeseries?days=7").json()["all_models"][0]
    assert m["cost_usd"] is None
    assert m["cost_partial"] is True
