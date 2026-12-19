import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from config_fixtures import login, seed_admin_password, seed_config

from ai_plan_insight import config_store, usage_store, web
from ai_plan_insight.config_service import ConfigService
from ai_plan_insight.usage_store import UTC8

TODAY = datetime.now(UTC8).date().isoformat()
YESTERDAY = (datetime.now(UTC8).date() - timedelta(days=1)).isoformat()


@pytest.fixture
def usage_db(tmp_path, monkeypatch):
    """Point web at a temp DB with an initialized, empty config."""
    db = seed_config(tmp_path / "usage.db")
    monkeypatch.setattr(web, "_usage_db_path", db)
    monkeypatch.setattr(web, "_config_path", str(tmp_path / "config.json"))
    monkeypatch.setattr(web, "_config_service", ConfigService(db))
    return db


@pytest.fixture
def admin_client(usage_db):
    seed_admin_password(usage_db)
    client = TestClient(web.app)
    login(client)
    return client


def _ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _utc8(y, mo, d, h=0, mi=0, s=0) -> int:
    return _ms(datetime(y, mo, d, h, mi, s, tzinfo=UTC8))


def _ev(key, ts_ms, model="claude-opus-5-5", **kw):
    base = {
        "event_key": key,
        "ts_ms": ts_ms,
        "model_id": model,
        "input_tokens": 10,
        "output_tokens": 5,
    }
    base.update(kw)
    return base


def _counts(db):
    with closing(sqlite3.connect(db)) as conn:
        tables = [
            "usage_event",
            "usage_point",
            "usage_point_archive",
            "usage_event_batch",
        ]
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


# ── schema ────────────────────────────────────────────────────


def test_init_schema_adds_origin_to_legacy_usage_point_table(tmp_path):
    """An older DB (usage_point without `origin`) upgrades via ALTER TABLE."""
    db = tmp_path / "old.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "CREATE TABLE usage_point ("
            "date TEXT NOT NULL, source_id TEXT NOT NULL, model_id TEXT NOT NULL, "
            "input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
            "updated_at TEXT NOT NULL, PRIMARY KEY (date, source_id, model_id))"
        )
        conn.execute(
            "INSERT INTO usage_point VALUES (?, ?, ?, ?, ?, ?)",
            (TODAY, "m1", "glm-5.2", 1, 2, TODAY),
        )
        conn.commit()
        usage_store.init_schema(conn)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(usage_point)")}
        assert "origin" in cols
        assert conn.execute("SELECT origin FROM usage_point").fetchone()[0] == "legacy"
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"usage_event", "usage_point_archive", "usage_event_batch"} <= tables
        indexes = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert {"idx_usage_event_source_date", "idx_usage_event_date"} <= indexes
        # idempotent
        usage_store.init_schema(conn)


# ── ingest: idempotency & counts ──────────────────────────────


def test_events_ingest_is_idempotent_and_counts(usage_db):
    client = TestClient(web.app)
    ev = _ev("e1", _utc8(2026, 12, 19, 10, 0), input_tokens=100, output_tokens=50)
    payload = {"source_id": "m1", "events": [ev]}

    r1 = client.post("/api/usage/events", json=payload)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["ok"] is True and b1["dry_run"] is False
    assert b1["received"] == 1
    assert (b1["inserted"], b1["updated"], b1["unchanged"]) == (1, 0, 0)
    assert b1["dates"] == ["2026-12-19"]
    assert b1["batch_id"]

    r2 = client.post("/api/usage/events", json=payload)
    b2 = r2.json()
    assert (b2["inserted"], b2["updated"], b2["unchanged"]) == (0, 0, 1)

    changed = dict(ev, input_tokens=200)
    r3 = client.post("/api/usage/events", json={"source_id": "m1", "events": [changed]})
    b3 = r3.json()
    assert (b3["inserted"], b3["updated"], b3["unchanged"]) == (0, 1, 0)

    with closing(sqlite3.connect(usage_db)) as conn:
        rows = conn.execute(
            "SELECT COUNT(*), SUM(input_tokens) FROM usage_event WHERE source_id='m1'"
        ).fetchone()
        assert rows == (1, 200)  # no duplicate rows
        pt = conn.execute(
            "SELECT SUM(input_tokens), origin FROM usage_point "
            "WHERE source_id='m1' AND date='2026-12-19'"
        ).fetchone()
        assert pt == (200, "events")
        batches = conn.execute("SELECT COUNT(*) FROM usage_event_batch").fetchone()[0]
        assert batches == 3


def test_events_batch_id_supplied_and_generated(usage_db):
    client = TestClient(web.app)
    r = client.post("/api/usage/events", json={
        "source_id": "m1", "batch_id": "my-batch",
        "events": [_ev("e1", _utc8(2026, 12, 19, 1))],
    })
    assert r.json()["batch_id"] == "my-batch"
    with closing(sqlite3.connect(usage_db)) as conn:
        row = conn.execute(
            "SELECT source_id, event_count, inserted, dates FROM usage_event_batch "
            "WHERE batch_id='my-batch'"
        ).fetchone()
        assert row == ("m1", 1, 1, '["2026-12-19"]')


def test_events_missing_source_id_returns_400(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/events", json={"events": []})
    assert resp.status_code == 400
    resp = client.post("/api/usage/events", json={"source_id": "", "events": []})
    assert resp.status_code == 400


# ── date bucket ───────────────────────────────────────────────


def test_events_date_derived_from_ts_across_utc8_midnight(usage_db):
    client = TestClient(web.app)
    # 2026-12-19 00:30 UTC+8 == 2026-12-18 16:30 UTC
    after_midnight = _utc8(2026, 12, 19, 0, 30)
    before_midnight = _utc8(2026, 12, 18, 23, 30)
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("a", after_midnight, date="1999-01-01"),
            _ev("b", before_midnight),
        ],
    })
    body = resp.json()
    assert body["dates"] == ["2026-12-18", "2026-12-19"]
    with closing(sqlite3.connect(usage_db)) as conn:
        got = dict(conn.execute(
            "SELECT event_key, date FROM usage_event WHERE source_id='m1'"
        ).fetchall())
        assert got == {"a": "2026-12-19", "b": "2026-12-18"}


def test_events_ts_zero_uses_provided_date(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("z", 0, date="2025-03-04")],
    })
    assert resp.status_code == 200
    assert resp.json()["dates"] == ["2025-03-04"]
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute("SELECT date FROM usage_event").fetchone()[0] == "2025-03-04"


def test_events_ts_zero_without_date_returns_422(usage_db):
    client = TestClient(web.app)
    resp = client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("z", 0)],
    })
    assert resp.status_code == 422


def test_events_accepts_tokscale_camel_case_and_matches_snake_case(usage_db):
    """The reporter forwards tokscale's camelCase event JSON verbatim; both
    casings must ingest to identical rows."""
    client = TestClient(web.app)
    ts = _utc8(2026, 12, 19, 10, 30)
    snake = {
        "event_key": "k1",
        "ts_ms": ts,
        "date": "2026-12-19",
        "client": "claude",
        "model_id": "claude-opus-5-5",
        "provider_id": "anthropic",
        "session_id": "sess-1",
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 20,
        "cache_write_tokens": 10,
        "reasoning_tokens": 5,
        "message_count": 3,
        "cost_usd": 1.25,
    }
    camel = {
        "eventKey": "k1",
        "timestamp": ts,
        "date": "2026-12-19",
        "client": "claude",
        "model": "claude-opus-5-5",
        "provider": "anthropic",
        "sessionId": "sess-1",
        "input": 100,
        "output": 50,
        "cacheRead": 20,
        "cacheWrite": 10,
        "reasoning": 5,
        "messageCount": 3,
        "cost": 1.25,
    }

    r_snake = client.post("/api/usage/events", json={"source_id": "m1", "events": [snake]})
    assert r_snake.status_code == 200, r_snake.text
    r_camel = client.post("/api/usage/events", json={"source_id": "m2", "events": [camel]})
    assert r_camel.status_code == 200, r_camel.text
    assert r_camel.json()["inserted"] == 1
    assert r_camel.json()["dates"] == ["2026-12-19"]

    with closing(sqlite3.connect(usage_db)) as conn:
        cols = (
            "event_key, ts_ms, date, client, model_id, provider_id, session_id, "
            "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
            "reasoning_tokens, message_count, cost_usd"
        )
        rows = {
            r[0]: r[1:]
            for r in conn.execute(
                f"SELECT source_id, {cols} FROM usage_event ORDER BY source_id"
            ).fetchall()
        }
    assert rows["m1"] == rows["m2"]
    assert rows["m2"] == (
        "k1", ts, "2026-12-19", "claude", "claude-opus-5-5", "anthropic",
        "sess-1", 100, 50, 20, 10, 5, 3, 1.25,
    )
    # re-sending the camelCase event is unchanged (idempotent key match)
    again = client.post("/api/usage/events", json={"source_id": "m2", "events": [camel]})
    assert again.json()["unchanged"] == 1


def test_events_empty_date_string_treated_as_none(usage_db):
    client = TestClient(web.app)
    # ts_ms > 0: derived date wins, empty date string is accepted
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [{
            "eventKey": "e1", "timestamp": _utc8(2026, 12, 19, 0, 30),
            "date": "", "model": "claude-opus-5-5", "input": 10, "output": 5,
        }],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["dates"] == ["2026-12-19"]
    # snake_case spelling too
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e2", _utc8(2026, 12, 18, 12), date="")],
    })
    assert resp.status_code == 200, resp.text
    # ts_ms == 0 with date "" still requires a real date -> 422
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e3", 0, date="")],
    })
    assert resp.status_code == 422


def test_events_validation_errors(usage_db):
    client = TestClient(web.app)
    assert client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("", 1000)],
    }).status_code == 422
    assert client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("x" * 201, 1000)],
    }).status_code == 422
    assert client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("e", -1)],
    }).status_code == 422
    assert client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("e", 1000, model="")],
    }).status_code == 422


def test_store_rejects_negative_ts_ms_matching_api_schema(tmp_path):
    """Store-level writes mirror the API's `ts_ms >= 0` rule (ts_ms == 0 stays
    valid with an explicit date); a direct negative timestamp is rejected."""
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        ok = usage_store.upsert_events(
            conn, "m1", [_ev("zero", 0, date="2026-12-19")]
        )
        conn.commit()
        assert ok["inserted"] == 1

        for bad in (-1, -86400000):
            with pytest.raises(ValueError, match="ts_ms"):
                usage_store.upsert_events(
                    conn, "m1", [_ev("neg", bad, date="2026-12-19")]
                )
            assert conn.in_transaction is False
            with pytest.raises(ValueError, match="ts_ms"):
                usage_store.preview_events(
                    conn, "m1", [_ev("neg", bad, date="2026-12-19")]
                )
            with pytest.raises(ValueError, match="ts_ms"):
                usage_store.event_bucket_date(bad, "2026-12-19")

        assert conn.execute("SELECT COUNT(*) FROM usage_event").fetchone()[0] == 1
    finally:
        conn.close()


# ── archive & replacement of legacy rows ──────────────────────


def test_first_event_batch_replaces_legacy_and_archives_once(usage_db):
    client = TestClient(web.app)
    day = "2026-12-19"
    # legacy daily report for that day
    r = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": day, "model_id": "claude-opus-5-5",
                    "input_tokens": 1000, "output_tokens": 500}],
    })
    assert r.json()["upserted"] == 1

    ts1 = _utc8(2026, 12, 19, 9)
    ts2 = _utc8(2026, 12, 19, 10)
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("e1", ts1, input_tokens=100, output_tokens=20,
                cache_read_tokens=5, cache_write_tokens=2, reasoning_tokens=1),
            _ev("e2", ts2, model="claude-sonnet-4-5", input_tokens=7, output_tokens=3),
        ],
    })
    assert resp.status_code == 200

    with closing(sqlite3.connect(usage_db)) as conn:
        points = conn.execute(
            "SELECT model_id, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, reasoning_tokens, origin FROM usage_point "
            "WHERE source_id='m1' AND date=? ORDER BY model_id",
            (day,),
        ).fetchall()
        assert points == [
            ("claude-opus-5-5", 100, 20, 5, 2, 1, "events"),
            ("claude-sonnet-4-5", 7, 3, 0, 0, 0, "events"),
        ]
        archive = conn.execute(
            "SELECT model_id, input_tokens, output_tokens, reason "
            "FROM usage_point_archive WHERE source_id='m1' AND date=?",
            (day,),
        ).fetchall()
        assert archive == [("claude-opus-5-5", 1000, 500, "replaced_by_events")]

    # second event batch for the same day must not overwrite the archive
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e3", ts2, model="claude-opus-5-5", input_tokens=1, output_tokens=1)],
    })
    with closing(sqlite3.connect(usage_db)) as conn:
        archive = conn.execute(
            "SELECT input_tokens, output_tokens FROM usage_point_archive "
            "WHERE source_id='m1' AND date=?",
            (day,),
        ).fetchall()
        assert archive == [(1000, 500)]
        # aggregated row now includes e1 + e3
        row = conn.execute(
            "SELECT input_tokens, output_tokens FROM usage_point "
            "WHERE source_id='m1' AND date=? AND model_id='claude-opus-5-5'",
            (day,),
        ).fetchone()
        assert row == (101, 21)


# ── legacy report interaction ─────────────────────────────────


def test_legacy_report_ignored_for_event_backed_date(usage_db):
    client = TestClient(web.app)
    day_backed = "2026-12-19"
    day_plain = "2026-12-18"
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", _utc8(2026, 12, 19, 10), input_tokens=100, output_tokens=0)],
    })
    # Non-event date updates normally
    r1 = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": day_plain, "model_id": "glm-5.2",
                    "input_tokens": 50, "output_tokens": 0}],
    })
    assert r1.json() == {"ok": True, "upserted": 1, "dropped": 0}
    # Event-backed date is dropped and its event rows stay intact
    r2 = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [
            {"date": day_backed, "model_id": "glm-5.2",
             "input_tokens": 999, "output_tokens": 0},
            {"date": day_plain, "model_id": "glm-5.2",
             "input_tokens": 60, "output_tokens": 0},
        ],
    })
    assert r2.json() == {"ok": True, "upserted": 1, "dropped": 1}

    with closing(sqlite3.connect(usage_db)) as conn:
        rows = conn.execute(
            "SELECT date, model_id, input_tokens, origin FROM usage_point "
            "WHERE source_id='m1' ORDER BY date, model_id"
        ).fetchall()
        assert rows == [
            (day_plain, "glm-5.2", 60, "legacy"),
            (day_backed, "claude-opus-5-5", 100, "events"),
        ]


def test_events_ignore_frozen_before_but_legacy_report_respects_it(usage_db):
    client = TestClient(web.app)
    # advance frozen_before to TODAY via a legacy report
    client.post("/api/usage/report", json={
        "source_id": "m1", "reported_at": TODAY,
        "points": [{"date": TODAY, "model_id": "glm-5.2",
                    "input_tokens": 10, "output_tokens": 0}],
    })
    with closing(sqlite3.connect(usage_db)) as conn:
        frozen = conn.execute(
            "SELECT frozen_before FROM source WHERE source_id='m1'"
        ).fetchone()[0]
    assert frozen == TODAY

    # legacy report for a frozen old date still dropped
    r = client.post("/api/usage/report", json={
        "source_id": "m1", "reported_at": TODAY,
        "points": [{"date": "2024-01-01", "model_id": "glm-5.2",
                    "input_tokens": 5, "output_tokens": 0}],
    })
    assert r.json() == {"ok": True, "upserted": 0, "dropped": 1}

    # events path writes the historical date and leaves frozen_before untouched
    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("old", _utc8(2024, 1, 1, 12), input_tokens=77, output_tokens=0)],
    })
    assert resp.status_code == 200
    assert resp.json()["inserted"] == 1
    with closing(sqlite3.connect(usage_db)) as conn:
        frozen2 = conn.execute(
            "SELECT frozen_before FROM source WHERE source_id='m1'"
        ).fetchone()[0]
        assert frozen2 == frozen
        row = conn.execute(
            "SELECT input_tokens, origin FROM usage_point "
            "WHERE source_id='m1' AND date='2024-01-01'"
        ).fetchone()
        assert row == (77, "events")


def test_events_touch_source_metadata_without_frozen_before(usage_db):
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1", "reported_at": TODAY,
        "points": [{"date": TODAY, "model_id": "glm-5.2",
                    "input_tokens": 1, "output_tokens": 0}],
    })
    with closing(sqlite3.connect(usage_db)) as conn:
        frozen = conn.execute(
            "SELECT frozen_before FROM source WHERE source_id='m1'"
        ).fetchone()[0]
    resp = client.post(
        "/api/usage/events",
        json={"source_id": "m1", "events": [_ev("e1", _utc8(2026, 12, 19, 1))]},
        headers={
            "X-Agent-Version": "1.2.3",
            "X-Tokscale-Version": "4.5.6",
            "X-Agent-Platform": "macos",
        },
    )
    assert resp.status_code == 200
    with closing(sqlite3.connect(usage_db)) as conn:
        row = conn.execute(
            "SELECT last_seen, last_ip, agent_version, tokscale_version, "
            "agent_platform, frozen_before, stale_dismissed_at, hidden_at "
            "FROM source WHERE source_id='m1'"
        ).fetchone()
        assert row[0] is not None
        assert row[2:] == ("1.2.3", "4.5.6", "macos", frozen, None, None)


# ── dry_run ───────────────────────────────────────────────────


def test_dry_run_writes_nothing_and_reports_diff(usage_db):
    client = TestClient(web.app)
    day = "2026-12-19"
    # legacy state: model A (100) and model B (50) on `day`
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": day, "model_id": "model-a", "input_tokens": 100, "output_tokens": 0},
            {"date": day, "model_id": "model-b", "input_tokens": 50, "output_tokens": 0},
        ],
    })
    # existing event on another date to check untouched-day handling
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("old", _utc8(2026, 12, 18, 12), model="model-c", input_tokens=9)],
    })
    before = _counts(usage_db)
    with closing(sqlite3.connect(usage_db)) as conn:
        source_before = conn.execute(
            "SELECT last_seen, last_ip, last_auth_at FROM source WHERE source_id='m1'"
        ).fetchone()

    resp = client.post("/api/usage/events", json={
        "source_id": "m1",
        "dry_run": True,
        "events": [
            _ev("n1", _utc8(2026, 12, 19, 1), model="model-a", input_tokens=120),
            _ev("n2", _utc8(2026, 12, 19, 2), model="model-c", input_tokens=30),
        ],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True and body["dry_run"] is True
    assert body["received"] == 2
    assert body["summary"] == {
        "dates": 1, "dates_changed": 1, "old_total": 150, "new_total": 160,
        "delta_total": 10,
    }
    day_diff = body["dates"][0]
    assert day_diff["date"] == day
    by_model = {m["model_id"]: m for m in day_diff["models"]}
    # model-a: 100 -> 120+5 = 125 = changed
    assert by_model["model-a"]["status"] == "changed"
    assert by_model["model-a"]["old_total"] == 100
    assert by_model["model-a"]["new_total"] == 125
    assert by_model["model-a"]["delta_total"] == 25
    # model-b: 50 -> 0 = removed
    assert by_model["model-b"]["status"] == "removed"
    assert by_model["model-b"]["new_total"] == 0
    # model-c: new 30+5 = 35
    assert by_model["model-c"]["status"] == "new"
    assert by_model["model-c"]["new_total"] == 35
    assert by_model["model-c"]["delta_total"] == 35

    # no writes at all
    assert _counts(usage_db) == before
    with closing(sqlite3.connect(usage_db)) as conn:
        source_after = conn.execute(
            "SELECT last_seen, last_ip, last_auth_at FROM source WHERE source_id='m1'"
        ).fetchone()
    assert source_after == source_before


def test_dry_run_unchanged_status(usage_db):
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": "2026-12-19", "model_id": "model-a",
             "input_tokens": 10, "output_tokens": 5},
        ],
    })
    body = client.post("/api/usage/events", json={
        "source_id": "m1", "dry_run": True,
        "events": [_ev("n1", _utc8(2026, 12, 19, 1), model="model-a",
                       input_tokens=10, output_tokens=5)],
    }).json()
    d = body["dates"][0]
    assert d["models"][0]["status"] == "unchanged"
    assert body["summary"]["dates_changed"] == 0
    assert body["summary"]["delta_total"] == 0


def test_dry_run_merges_existing_events_by_key(usage_db):
    client = TestClient(web.app)
    ts = _utc8(2026, 12, 19, 10)
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("e1", ts, model="model-a", input_tokens=10),
            _ev("e2", ts, model="model-a", input_tokens=20),
        ],
    })
    # re-send e2 with new tokens -> new total = 10 + 50 = 60
    body = client.post("/api/usage/events", json={
        "source_id": "m1", "dry_run": True,
        "events": [_ev("e2", ts, model="model-a", input_tokens=50)],
    }).json()
    d = body["dates"][0]
    # e1: 10+5 = 15 unchanged; e2: 20+5 = 25 -> 50+5 = 55 => 40 -> 70
    assert d["old_total"] == 40
    assert d["new_total"] == 70
    assert d["models"][0]["status"] == "changed"


def test_dry_run_does_not_write_batch_or_events(usage_db):
    client = TestClient(web.app)
    before = _counts(usage_db)
    client.post("/api/usage/events", json={
        "source_id": "fresh-source", "dry_run": True,
        "events": [_ev("e1", _utc8(2026, 12, 19, 1))],
    })
    assert _counts(usage_db) == before
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM source WHERE source_id='fresh-source'"
        ).fetchone()[0] == 0


# ── rollback ──────────────────────────────────────────────────


def test_rollback_restores_archived_legacy_rows(usage_db, admin_client):
    day = "2026-12-19"
    client = admin_client
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": day, "model_id": "model-a", "input_tokens": 100, "output_tokens": 50},
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("e1", _utc8(2026, 12, 19, 10), model="model-a", input_tokens=10),
            _ev("e2", _utc8(2026, 12, 19, 11), model="model-b", input_tokens=20),
        ],
    })
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": [day],
    })
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "deleted_events": 2,
        "affected_dates": [day],
        "restored_points": 1,
        "deleted_event_points": 2,
    }
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM usage_event").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM usage_point_archive").fetchone()[0] == 0
        points = conn.execute(
            "SELECT model_id, input_tokens, output_tokens, origin FROM usage_point "
            "WHERE source_id='m1' AND date=?",
            (day,),
        ).fetchall()
        assert points == [("model-a", 100, 50, "legacy")]


def test_rollback_null_dates_removes_all_source_events(usage_db, admin_client):
    client = admin_client
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("e1", _utc8(2026, 12, 19, 10), input_tokens=10),
            _ev("e2", _utc8(2026, 12, 18, 10), input_tokens=20),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [_ev("other", _utc8(2026, 12, 19, 10), input_tokens=5)],
    })
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": None,
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted_events"] == 2
    assert body["affected_dates"] == ["2026-12-18", "2026-12-19"]
    assert body["restored_points"] == 0
    assert body["deleted_event_points"] == 2
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_event WHERE source_id='m1'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_event WHERE source_id='m2'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point WHERE source_id='m1'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point WHERE source_id='m2'"
        ).fetchone()[0] == 1


def test_cross_day_event_correction_restores_archived_legacy_point(usage_db, admin_client):
    """Moving an event_key to another day clears the old day's events; its
    archived legacy snapshot must become the effective point again (not vanish),
    and archive/coverage must stay consistent."""
    client = admin_client
    legacy_day = "2026-12-18"
    new_day = "2026-12-19"

    r = client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": legacy_day, "model_id": "model-a",
                    "input_tokens": 1000, "output_tokens": 500}],
    })
    assert r.status_code == 200

    ts_old = _utc8(2026, 12, 18, 9)
    ts_new = _utc8(2026, 12, 19, 9)
    r = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", ts_old, model="model-a",
                       input_tokens=10, output_tokens=5)],
    })
    assert r.status_code == 200
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point_archive "
            "WHERE source_id='m1' AND date=?",
            (legacy_day,),
        ).fetchone()[0] == 1

    # Same event_key corrected to the next day.
    r = client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", ts_new, model="model-a",
                       input_tokens=10, output_tokens=5)],
    })
    assert r.status_code == 200
    body = r.json()
    assert (body["inserted"], body["updated"], body["unchanged"]) == (0, 1, 0)
    assert body["dates"] == [legacy_day, new_day]

    with closing(sqlite3.connect(usage_db)) as conn:
        events = conn.execute(
            "SELECT event_key, date FROM usage_event WHERE source_id='m1'"
        ).fetchall()
        assert events == [("e1", new_day)]
        points = conn.execute(
            "SELECT date, model_id, input_tokens, output_tokens, origin "
            "FROM usage_point WHERE source_id='m1' ORDER BY date, model_id"
        ).fetchall()
        assert points == [
            (legacy_day, "model-a", 1000, 500, "legacy"),
            (new_day, "model-a", 10, 5, "events"),
        ]
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point_archive WHERE source_id='m1'"
        ).fetchone()[0] == 0

    # Dashboard timeseries agrees with the effective usage_point rows.
    ts = client.get(
        "/api/usage/timeseries", params={"from": legacy_day, "to": new_day}
    ).json()
    by_date = {d["date"]: d for d in ts["days"]}
    assert by_date[legacy_day]["models"][0]["total"] == 1500
    assert by_date[legacy_day]["has_events"] is False
    assert by_date[new_day]["models"][0]["total"] == 15
    assert by_date[new_day]["has_events"] is True

    # Coverage summary/detail agrees too (no archive-only contradiction).
    cov = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "m1"}
    ).json()
    summary = cov["sources"][0]
    assert summary["legacy_days"] == 1
    assert summary["events_days"] == 1
    assert summary["total_events"] == 1
    assert summary["archived_rows"] == 0
    assert summary["archived_days"] == 0
    assert summary["first_event_date"] == new_day
    assert summary["last_event_date"] == new_day
    assert cov["days"] == [
        {
            "date": legacy_day, "origin": "legacy", "event_count": 0,
            "archived_rows": 0,
            "input_tokens": 1000, "output_tokens": 500,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 1500,
        },
        {
            "date": new_day, "origin": "events", "event_count": 1,
            "archived_rows": 0,
            "input_tokens": 10, "output_tokens": 5,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 15,
        },
    ]


def test_rollback_null_dates_includes_archive_only_day(usage_db, admin_client):
    """`dates=None` must also cover days that only retain an archived legacy
    snapshot (no events or origin='events' rows), restoring them to legacy."""
    client = admin_client
    archive_day = "2026-12-18"
    event_day = "2026-12-19"
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": archive_day, "model_id": "model-a",
                    "input_tokens": 1000, "output_tokens": 500}],
    })
    # Simulate an archive-only day directly (the state older code could leave
    # behind after a cross-day correction).
    with closing(sqlite3.connect(usage_db)) as conn:
        conn.execute(
            "INSERT INTO usage_point_archive "
            "(date, source_id, model_id, input_tokens, output_tokens, "
            " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
            " updated_at, archived_at, reason) "
            "VALUES (?, 'm1', 'model-a', 1000, 500, 0, 0, 0, ?, ?, ?)",
            (archive_day, archive_day, event_day, "replaced_by_events"),
        )
        conn.execute(
            "DELETE FROM usage_point WHERE source_id='m1' AND date=?",
            (archive_day,),
        )
        conn.commit()
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", _utc8(2026, 12, 19, 10),
                       input_tokens=7, output_tokens=3)],
    })

    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": None,
    })
    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "deleted_events": 1,
        "affected_dates": [archive_day, event_day],
        "restored_points": 1,
        "deleted_event_points": 1,
    }
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point_archive WHERE source_id='m1'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT date, model_id, input_tokens, output_tokens, origin "
            "FROM usage_point WHERE source_id='m1' ORDER BY date"
        ).fetchall() == [(archive_day, "model-a", 1000, 500, "legacy")]

    # Explicit `dates=[...]` restores an archive-only day too.
    with closing(sqlite3.connect(usage_db)) as conn:
        conn.execute(
            "DELETE FROM usage_point WHERE source_id='m1' AND date=?",
            (archive_day,),
        )
        conn.execute(
            "INSERT INTO usage_point_archive "
            "(date, source_id, model_id, input_tokens, output_tokens, "
            " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
            " updated_at, archived_at, reason) "
            "VALUES (?, 'm1', 'model-a', 1000, 500, 0, 0, 0, ?, ?, ?)",
            (archive_day, archive_day, event_day, "replaced_by_events"),
        )
        conn.commit()
    resp2 = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": [archive_day],
    })
    assert resp2.status_code == 200
    assert resp2.json() == {
        "ok": True,
        "deleted_events": 0,
        "affected_dates": [archive_day],
        "restored_points": 1,
        "deleted_event_points": 0,
    }
    with closing(sqlite3.connect(usage_db)) as conn:
        assert conn.execute(
            "SELECT date, model_id, input_tokens, output_tokens, origin "
            "FROM usage_point WHERE source_id='m1'"
        ).fetchall() == [(archive_day, "model-a", 1000, 500, "legacy")]
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point_archive WHERE source_id='m1'"
        ).fetchone()[0] == 0


def test_rollback_unknown_source_404_and_bad_date_400(usage_db, admin_client):
    client = admin_client
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "nope", "dates": None,
    })
    assert resp.status_code == 404
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": ["2026/12/19"],
    })
    assert resp.status_code == 400
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": ["2026-02-30"],
    })
    assert resp.status_code == 400


def test_rollback_requires_admin(usage_db):
    seed_admin_password(usage_db)
    client = TestClient(web.app)
    resp = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": None,
    })
    assert resp.status_code == 401


# ── hourly endpoint ───────────────────────────────────────────


def test_hourly_endpoint_aggregation_alias_and_source_filter(usage_db, monkeypatch):
    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_aliases(conn, {"Opus Label": ["claude-opus-5-5", "opus-alias"]})
    monkeypatch.setattr(web, "_config_service", ConfigService(usage_db))
    client = TestClient(web.app)
    day = "2026-12-19"
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("a", _utc8(2026, 12, 19, 9, 15), model="claude-opus-5-5",
                input_tokens=100, output_tokens=10),
            _ev("b", _utc8(2026, 12, 19, 9, 45), model="opus-alias",
                input_tokens=50, output_tokens=0),
            _ev("c", 0, date=day, model="claude-opus-5-5",
                input_tokens=7, output_tokens=3),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [
            _ev("d", _utc8(2026, 12, 19, 9, 30), model="glm-5.2",
                input_tokens=1, output_tokens=1),
        ],
    })

    resp = client.get("/api/usage/hourly", params={"date": day})
    assert resp.status_code == 200
    body = resp.json()
    assert body["date"] == day
    assert body["has_events"] is True
    assert body["event_count"] == 4
    assert len(body["hours"]) == 24
    assert [h["hour"] for h in body["hours"]] == list(range(24))

    hour9 = body["hours"][9]
    assert hour9["total"] == 100 + 10 + 50 + 1 + 1
    labels = {m["label"]: m for m in hour9["models"]}
    assert set(labels) == {"Opus Label", "glm-5.2"}
    opus = labels["Opus Label"]
    assert opus["raw_ids"] == ["claude-opus-5-5", "opus-alias"]
    assert opus["input_tokens"] == 150
    assert opus["output_tokens"] == 10
    assert opus["total"] == 160

    # ts_ms == 0 lands in hour 0
    hour0 = body["hours"][0]
    assert hour0["total"] == 10
    assert hour0["models"][0]["label"] == "Opus Label"

    # source filter
    body_m1 = client.get("/api/usage/hourly", params={"date": day, "source_id": "m1"}).json()
    assert body_m1["event_count"] == 3
    hour9_m1 = body_m1["hours"][9]
    assert {m["label"] for m in hour9_m1["models"]} == {"Opus Label"}
    assert hour9_m1["models"][0]["total"] == 160

    # empty day
    empty = client.get("/api/usage/hourly", params={"date": "2020-01-01"}).json()
    assert empty["has_events"] is False
    assert empty["event_count"] == 0
    assert len(empty["hours"]) == 24
    assert all(h["total"] == 0 and h["models"] == [] for h in empty["hours"])

    # bad date
    assert client.get("/api/usage/hourly", params={"date": "2026/12/19"}).status_code == 422
    assert client.get("/api/usage/hourly", params={"date": "2026-02-30"}).status_code == 422


# ── events list endpoint ──────────────────────────────────────


def test_events_list_ordering_pagination_filters_alias(usage_db, monkeypatch):
    with closing(sqlite3.connect(usage_db)) as conn:
        config_store.replace_aliases(conn, {"Opus Label": ["claude-opus-5-5"]})
    monkeypatch.setattr(web, "_config_service", ConfigService(usage_db))
    client = TestClient(web.app)
    day = "2026-12-19"
    t1 = _utc8(2026, 12, 19, 8, 0)
    t2 = _utc8(2026, 12, 19, 9, 0)
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("b", t2, model="claude-opus-5-5", input_tokens=5,
                cost_usd=0.25, message_count=2, client="claude",
                provider_id="anthropic", session_id="s1"),
            _ev("a", t1, model="claude-opus-5-5", input_tokens=1),
            _ev("c", t2, model="glm-5.2", input_tokens=3),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [_ev("d", t1, model="glm-5.2", input_tokens=4)],
    })

    body = client.get("/api/usage/events", params={"date": day}).json()
    assert body["date"] == day
    assert body["total"] == 4
    assert body["limit"] == 200 and body["offset"] == 0
    keys = [(e["source_id"], e["event_key"]) for e in body["events"]]
    # ordered by ts_ms, event_key (t1 < t2, keys tie-break)
    assert keys == [("m1", "a"), ("m2", "d"), ("m1", "b"), ("m1", "c")]

    b = next(e for e in body["events"] if e["event_key"] == "b")
    assert b["model_id"] == "claude-opus-5-5"
    assert b["label"] == "Opus Label"
    assert b["client"] == "claude"
    assert b["provider_id"] == "anthropic"
    assert b["session_id"] == "s1"
    assert b["input_tokens"] == 5
    assert b["output_tokens"] == 5
    assert b["total"] == 10
    assert b["message_count"] == 2
    assert b["cost_usd"] == 0.25
    # ISO8601 in UTC+8
    assert b["time"] == "2026-12-19T09:00:00+08:00"

    # pagination
    page = client.get("/api/usage/events", params={"date": day, "limit": 2, "offset": 1}).json()
    assert page["total"] == 4
    assert page["limit"] == 2 and page["offset"] == 1
    assert [e["event_key"] for e in page["events"]] == ["d", "b"]
    # limit clamp to 1000
    clamped = client.get("/api/usage/events", params={"date": day, "limit": 5000}).json()
    assert clamped["limit"] == 1000
    neg = client.get("/api/usage/events", params={"date": day, "offset": -5}).json()
    assert neg["offset"] == 0

    # filters
    by_source = client.get(
        "/api/usage/events", params={"date": day, "source_id": "m2"}
    ).json()
    assert [e["event_key"] for e in by_source["events"]] == ["d"]
    by_model = client.get(
        "/api/usage/events", params={"date": day, "model_id": "glm-5.2"}
    ).json()
    assert [e["event_key"] for e in by_model["events"]] == ["d", "c"]
    both = client.get(
        "/api/usage/events",
        params={"date": day, "source_id": "m1", "model_id": "glm-5.2"},
    ).json()
    assert [e["event_key"] for e in both["events"]] == ["c"]

    assert client.get("/api/usage/events", params={"date": "bad"}).status_code == 422


# ── timeseries from/to ────────────────────────────────────────


def test_timeseries_from_to_range_and_empty_day_fill(usage_db):
    client = TestClient(web.app)
    client.post("/api/usage/report", json={
        "source_id": "m1", "points": [
            {"date": "2026-05-03", "model_id": "glm-5.2", "input_tokens": 100, "output_tokens": 0},
        ],
    })
    resp = client.get("/api/usage/timeseries", params={"from": "2026-05-01", "to": "2026-05-05"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["range_days"] == 5
    assert [d["date"] for d in body["days"]] == [
        "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    ]
    by_date = {d["date"]: d for d in body["days"]}
    assert by_date["2026-05-02"]["models"] == []
    assert by_date["2026-05-03"]["models"][0]["total"] == 100
    assert body["models"][0]["grand_total"] == 100
    assert body["sources"] == [{"source_id": "m1", "label": None}]

    # range outside data -> empty days array like the days builder
    empty = client.get(
        "/api/usage/timeseries", params={"from": "2020-01-01", "to": "2020-01-03"}
    ).json()
    assert empty["range_days"] == 3
    assert empty["days"] == []
    assert empty["models"] == []

    # single-day range
    one = client.get(
        "/api/usage/timeseries", params={"from": "2026-05-03", "to": "2026-05-03"}
    ).json()
    assert one["range_days"] == 1
    assert [d["date"] for d in one["days"]] == ["2026-05-03"]

    # days behaviour still works alongside
    assert client.get("/api/usage/timeseries?days=7").json()["range_days"] == 7


def test_timeseries_from_to_validation_errors(usage_db):
    client = TestClient(web.app)
    assert client.get(
        "/api/usage/timeseries", params={"from": "2026-05-05", "to": "2026-05-01"}
    ).status_code == 422
    assert client.get(
        "/api/usage/timeseries", params={"from": "2026/05/01", "to": "2026-05-05"}
    ).status_code == 422
    assert client.get(
        "/api/usage/timeseries", params={"from": "2026-05-01", "to": "bad"}
    ).status_code == 422
    assert client.get(
        "/api/usage/timeseries", params={"from": "2026-05-01"}
    ).status_code == 422
    # span > 366 days (366 inclusive is allowed, 367 is not)
    assert client.get(
        "/api/usage/timeseries", params={"from": "2024-01-01", "to": "2024-12-31"}
    ).status_code == 200  # 2024 is a leap year -> 366 days inclusive
    assert client.get(
        "/api/usage/timeseries", params={"from": "2024-01-01", "to": "2025-01-01"}
    ).status_code == 422  # 367 days


# ── exclude / hour filters & timeseries has_events ────────────


def test_timeseries_days_report_has_events_and_event_count(usage_db):
    client = TestClient(web.app)
    # 2026-12-19: two event rows from m1; 2026-12-20: one event from m2;
    # 2026-12-21: legacy daily report only (no usage_event rows).
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("a", _utc8(2026, 12, 19, 9), input_tokens=10),
            _ev("b", _utc8(2026, 12, 19, 10), input_tokens=20),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [_ev("c", _utc8(2026, 12, 20, 9), input_tokens=30)],
    })
    client.post("/api/usage/report", json={
        "source_id": "m3",
        "points": [{"date": "2026-12-21", "model_id": "glm-5.2",
                    "input_tokens": 50, "output_tokens": 0}],
    })

    body = client.get(
        "/api/usage/timeseries", params={"from": "2026-12-18", "to": "2026-12-22"}
    ).json()
    by_date = {d["date"]: d for d in body["days"]}
    assert by_date["2026-12-18"]["has_events"] is False  # empty fill day
    assert by_date["2026-12-18"]["event_count"] == 0
    assert by_date["2026-12-19"]["has_events"] is True
    assert by_date["2026-12-19"]["event_count"] == 2
    assert by_date["2026-12-20"]["has_events"] is True
    assert by_date["2026-12-20"]["event_count"] == 1
    # legacy-only day: usage_point row present but no events
    assert by_date["2026-12-21"]["has_events"] is False
    assert by_date["2026-12-21"]["event_count"] == 0
    assert by_date["2026-12-21"]["models"][0]["total"] == 50

    # exclude filter: m1 excluded -> 12-19 no longer counts events
    excluded = client.get(
        "/api/usage/timeseries",
        params={"from": "2026-12-18", "to": "2026-12-22", "exclude_source_id": "m1"},
    ).json()
    ex_by_date = {d["date"]: d for d in excluded["days"]}
    assert ex_by_date["2026-12-19"]["has_events"] is False
    assert ex_by_date["2026-12-19"]["event_count"] == 0
    assert ex_by_date["2026-12-20"]["has_events"] is True
    assert ex_by_date["2026-12-20"]["event_count"] == 1

    # exclude m2 as well -> 12-20 drops out of events too
    both = client.get(
        "/api/usage/timeseries",
        params=[
            ("from", "2026-12-18"),
            ("to", "2026-12-22"),
            ("exclude_source_id", "m1"),
            ("exclude_source_id", "m2"),
        ],
    ).json()
    assert all(d["event_count"] == 0 and d["has_events"] is False for d in both["days"])


def test_hourly_exclude_source_filter_and_combined_with_source_id(usage_db):
    client = TestClient(web.app)
    day = "2026-12-19"
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("a", _utc8(2026, 12, 19, 9), input_tokens=100, output_tokens=0),
            _ev("z", 0, date=day, input_tokens=7, output_tokens=3),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [_ev("b", _utc8(2026, 12, 19, 9), input_tokens=10, output_tokens=0)],
    })
    client.post("/api/usage/events", json={
        "source_id": "m3",
        "events": [_ev("c", _utc8(2026, 12, 19, 9), input_tokens=1, output_tokens=0)],
    })

    ex = client.get(
        "/api/usage/hourly", params={"date": day, "exclude_source_id": "m2"}
    ).json()
    assert ex["has_events"] is True
    assert ex["event_count"] == 3  # m1 a + z, m3 c
    assert ex["hours"][9]["total"] == 101  # 100 (m1) + 1 (m3)

    ex2 = client.get(
        "/api/usage/hourly",
        params=[("date", day), ("exclude_source_id", "m2"), ("exclude_source_id", "m3")],
    ).json()
    assert ex2["event_count"] == 2
    assert ex2["hours"][9]["models"][0]["total"] == 100
    assert ex2["hours"][0]["total"] == 10

    # all sources excluded -> empty like a day without events
    none = client.get(
        "/api/usage/hourly",
        params=[
            ("date", day),
            ("exclude_source_id", "m1"),
            ("exclude_source_id", "m2"),
            ("exclude_source_id", "m3"),
        ],
    ).json()
    assert none["has_events"] is False
    assert none["event_count"] == 0
    assert all(h["total"] == 0 for h in none["hours"])

    # source_id and exclude together: only m1, minus m1 -> empty
    combo = client.get(
        "/api/usage/hourly",
        params={"date": day, "source_id": "m1", "exclude_source_id": "m2"},
    ).json()
    assert combo["event_count"] == 2
    assert combo["hours"][9]["total"] == 100
    disjoint = client.get(
        "/api/usage/hourly",
        params={"date": day, "source_id": "m1", "exclude_source_id": "m1"},
    ).json()
    assert disjoint["has_events"] is False
    assert disjoint["event_count"] == 0


def test_events_list_hour_filter_exclude_and_validation(usage_db):
    client = TestClient(web.app)
    day = "2026-12-19"
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [
            _ev("z", 0, date=day, input_tokens=5),
            _ev("h9a", _utc8(2026, 12, 19, 9, 0), input_tokens=1),
            _ev("h9b", _utc8(2026, 12, 19, 9, 59), input_tokens=2),
            _ev("h10", _utc8(2026, 12, 19, 10, 0), input_tokens=3),
            _ev("h23", _utc8(2026, 12, 19, 23, 30), input_tokens=4),
        ],
    })
    client.post("/api/usage/events", json={
        "source_id": "m2",
        "events": [_ev("other9", _utc8(2026, 12, 19, 9, 30), input_tokens=6)],
    })

    # hour 0 includes the ts_ms == 0 event
    h0 = client.get("/api/usage/events", params={"date": day, "hour": 0}).json()
    assert [e["event_key"] for e in h0["events"]] == ["z"]
    assert h0["total"] == 1

    h9 = client.get("/api/usage/events", params={"date": day, "hour": 9}).json()
    assert [e["event_key"] for e in h9["events"]] == ["h9a", "other9", "h9b"]
    assert h9["total"] == 3

    h23 = client.get("/api/usage/events", params={"date": day, "hour": 23}).json()
    assert [e["event_key"] for e in h23["events"]] == ["h23"]

    # hour with no events
    empty = client.get("/api/usage/events", params={"date": day, "hour": 12}).json()
    assert empty["total"] == 0 and empty["events"] == []

    # total counts after hour + exclude filters (paginated too)
    filtered = client.get(
        "/api/usage/events",
        params={"date": day, "hour": 9, "exclude_source_id": "m2", "limit": 1, "offset": 0},
    ).json()
    assert filtered["total"] == 2
    assert [e["event_key"] for e in filtered["events"]] == ["h9a"]
    page2 = client.get(
        "/api/usage/events",
        params={"date": day, "hour": 9, "exclude_source_id": "m2", "limit": 1, "offset": 1},
    ).json()
    assert [e["event_key"] for e in page2["events"]] == ["h9b"]

    all_day = client.get(
        "/api/usage/events", params={"date": day, "exclude_source_id": "m2"}
    ).json()
    assert all_day["total"] == 5
    assert all(e["source_id"] == "m1" for e in all_day["events"])

    # exclude + source_id together
    disjoint = client.get(
        "/api/usage/events",
        params={"date": day, "source_id": "m1", "exclude_source_id": "m1"},
    ).json()
    assert disjoint["total"] == 0

    # out-of-range hour is a 422
    for bad in (-1, 24, 99):
        assert client.get(
            "/api/usage/events", params={"date": day, "hour": bad}
        ).status_code == 422
    assert client.get(
        "/api/usage/events", params={"date": day, "hour": "x"}
    ).status_code == 422


# ── push auth ─────────────────────────────────────────────────


def test_events_endpoint_enforces_push_auth(tmp_path, monkeypatch):
    db = seed_config(
        tmp_path / "usage.db", push_auth_secret="abc", enforce_push_auth=True,
    )
    monkeypatch.setattr(web, "_usage_db_path", db)
    monkeypatch.setattr(web, "_config_path", str(tmp_path / "config.json"))
    monkeypatch.setattr(web, "_config_service", ConfigService(db))
    client = TestClient(web.app)
    payload = {"source_id": "m1", "events": [_ev("e1", _utc8(2026, 12, 19, 1))]}

    assert client.post("/api/usage/events", json=payload).status_code == 401
    assert client.post(
        "/api/usage/events", json=payload, headers={"Authorization": "Bearer wrong"}
    ).status_code == 401
    # dry_run still enforces auth
    assert client.post(
        "/api/usage/events", json=dict(payload, dry_run=True)
    ).status_code == 401

    ok = client.post(
        "/api/usage/events", json=payload, headers={"Authorization": "Bearer abc"}
    )
    assert ok.status_code == 200
    with closing(sqlite3.connect(db)) as conn:
        row = usage_store.get_source_auth_status(conn)
        assert row[0]["auth_valid"] is True
        assert conn.execute("SELECT COUNT(*) FROM usage_event").fetchone()[0] == 1


def test_events_endpoint_soft_auth_records_invalid(tmp_path, monkeypatch):
    db = seed_config(tmp_path / "usage.db", push_auth_secret="abc", enforce_push_auth=False)
    monkeypatch.setattr(web, "_usage_db_path", db)
    monkeypatch.setattr(web, "_config_path", str(tmp_path / "config.json"))
    monkeypatch.setattr(web, "_config_service", ConfigService(db))
    client = TestClient(web.app)
    resp = client.post("/api/usage/events", json={
        "source_id": "m1", "events": [_ev("e1", _utc8(2026, 12, 19, 1))],
    })
    assert resp.status_code == 200
    with closing(sqlite3.connect(db)) as conn:
        row = usage_store.get_source_auth_status(conn)
        assert row[0]["auth_valid"] is False
        assert row[0]["last_auth_at"] is not None


# ── write transaction hardening ───────────────────────────────


def _fresh_store(tmp_path):
    db = tmp_path / "txn.db"
    usage_store.init_db(db)
    return db


def test_upsert_points_holds_immediate_write_txn_before_read_check(tmp_path, monkeypatch):
    """A legacy report must take the write lock before checking event-backed
    dates; otherwise a concurrent event batch could commit between the SELECT
    and the legacy write and then be overwritten by the legacy rows."""
    db = _fresh_store(tmp_path)
    conn1 = sqlite3.connect(db, timeout=5)
    conn2 = sqlite3.connect(db, timeout=0.05)
    ev = _ev("e1", _utc8(2026, 12, 19, 10), input_tokens=100, output_tokens=0)
    raced: dict[str, object] = {}
    real_dates = usage_store._dates_with_events

    def racing_dates(conn, source_id, dates):
        try:
            usage_store.upsert_events(conn2, source_id, [ev])
            conn2.commit()
            raced["ok"] = True
        except sqlite3.OperationalError as exc:
            raced["locked"] = str(exc)
        return real_dates(conn, source_id, dates)

    monkeypatch.setattr(usage_store, "_dates_with_events", racing_dates)
    try:
        written, dropped = usage_store.upsert_points(
            conn1,
            "m1",
            [{"date": "2026-12-19", "model_id": "glm-5.2",
              "input_tokens": 999, "output_tokens": 0}],
        )
        conn1.commit()
    finally:
        conn1.close()
        conn2.close()

    assert "locked" in raced and "ok" not in raced
    assert (written, dropped) == (1, 0)
    with closing(sqlite3.connect(db)) as conn:
        pt = conn.execute(
            "SELECT input_tokens, origin FROM usage_point "
            "WHERE source_id='m1' AND date='2026-12-19'"
        ).fetchone()
    assert pt == (999, "legacy")


def test_upsert_points_rolls_back_own_transaction_on_error(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO usage_point "
            "(date, source_id, model_id, input_tokens, output_tokens, updated_at, origin) "
            "VALUES ('2026-12-19', 'm1', 'old-model', 5, 0, '2026-12-19', 'legacy')"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            usage_store.upsert_points(
                conn,
                "m1",
                [
                    {"date": "2026-12-19", "model_id": "new-model",
                     "input_tokens": 10, "output_tokens": 0},
                    {"date": "2026-12-19", "model_id": None,
                     "input_tokens": 1, "output_tokens": 0},
                ],
            )
        assert conn.in_transaction is False
        rows = conn.execute(
            "SELECT model_id, input_tokens, origin FROM usage_point WHERE source_id='m1'"
        ).fetchall()
        assert rows == [("old-model", 5, "legacy")]
        # the lock was released, so another writer can start immediately
        other = sqlite3.connect(db, timeout=0.05)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
    finally:
        conn.close()


def test_upsert_events_rolls_back_own_transaction_on_error(tmp_path, monkeypatch):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)

    def boom(*args, **kwargs):
        raise RuntimeError("recompute failed")

    monkeypatch.setattr(usage_store, "_recompute_usage_point_day", boom)
    try:
        with pytest.raises(RuntimeError):
            usage_store.upsert_events(conn, "m1", [_ev("e1", _utc8(2026, 12, 19, 10))])
        assert conn.in_transaction is False
        assert conn.execute("SELECT COUNT(*) FROM usage_event").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 0
    finally:
        conn.close()


def test_rollback_events_rolls_back_own_transaction_on_error(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        usage_store.upsert_points(conn, "m1", [
            {"date": "2026-12-19", "model_id": "model-a",
             "input_tokens": 100, "output_tokens": 50},
        ])
        conn.commit()
        usage_store.upsert_events(conn, "m1", [
            _ev("e1", _utc8(2026, 12, 19, 10), model="model-a", input_tokens=10),
        ])
        conn.commit()
        conn.execute(
            "CREATE TRIGGER fail_restore BEFORE INSERT ON usage_point "
            "WHEN NEW.origin = 'legacy' BEGIN SELECT RAISE(ABORT, 'restore blocked'); END"
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            usage_store.rollback_events(conn, "m1", ["2026-12-19"])
        assert conn.in_transaction is False
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_event WHERE source_id='m1'"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT origin FROM usage_point WHERE source_id='m1'"
        ).fetchone()[0] == "events"
        assert conn.execute(
            "SELECT COUNT(*) FROM usage_point_archive WHERE source_id='m1'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_write_paths_use_begin_immediate_and_join_caller_txn(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    sqls: list[str] = []
    conn.set_trace_callback(sqls.append)
    try:
        usage_store.upsert_points(conn, "m1", [])
        conn.commit()
        assert any(s.strip().upper().startswith("BEGIN IMMEDIATE") for s in sqls)
        sqls.clear()

        usage_store.upsert_events(conn, "m1", [_ev("e1", _utc8(2026, 12, 19, 1))])
        conn.commit()
        assert any(s.strip().upper().startswith("BEGIN IMMEDIATE") for s in sqls)
        sqls.clear()

        usage_store.rollback_events(conn, "m1", ["2026-12-19"])
        conn.commit()
        assert any(s.strip().upper().startswith("BEGIN IMMEDIATE") for s in sqls)
        sqls.clear()

        # dry_run preview never opens a write transaction
        usage_store.preview_events(conn, "m1", [_ev("e2", _utc8(2026, 12, 19, 2))])
        assert not any("BEGIN IMMEDIATE" in s.upper() for s in sqls)
        assert conn.in_transaction is False

        # a caller-owned transaction is joined rather than restarted
        conn.set_trace_callback(None)
        conn.execute("BEGIN")
        usage_store.upsert_points(conn, "m2", [])
        assert conn.in_transaction is True
        conn.rollback()
        assert conn.execute(
            "SELECT COUNT(*) FROM source WHERE source_id='m2'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


# ── event indexes & SQL hourly aggregation ────────────────────

_NEW_EVENT_INDEXES = {
    "idx_usage_event_date_ts_key",
    "idx_usage_event_source_date_ts_key",
    "idx_usage_event_date_hourly",
}


def test_init_schema_creates_and_backfills_event_query_indexes(tmp_path):
    db = tmp_path / "old.db"
    with closing(sqlite3.connect(db)) as conn:
        usage_store.init_schema(conn)
        for name in _NEW_EVENT_INDEXES:
            conn.execute(f"DROP INDEX IF EXISTS {name}")
        conn.commit()
        before = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert not (_NEW_EVENT_INDEXES & before)

        usage_store.init_schema(conn)  # existing DB upgraded in place
        after = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert _NEW_EVENT_INDEXES <= after

        usage_store.init_schema(conn)  # idempotent
        again = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        assert again == after


def test_event_query_plans_use_new_indexes(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        hour_sql = usage_store._EVENT_HOUR_SQL

        def plan(sql, params=()):
            return " | ".join(
                r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )

        p_list = plan(
            "SELECT event_key, ts_ms FROM usage_event WHERE date = ? "
            "ORDER BY ts_ms, event_key LIMIT 200 OFFSET 0",
            ("2026-12-19",),
        )
        assert "idx_usage_event_date_ts_key" in p_list
        assert "TEMP B-TREE" not in p_list

        p_src = plan(
            "SELECT event_key, ts_ms FROM usage_event WHERE date = ? AND source_id = ? "
            "ORDER BY ts_ms, event_key LIMIT 200 OFFSET 0",
            ("2026-12-19", "m1"),
        )
        assert "idx_usage_event_source_date_ts_key" in p_src
        assert "TEMP B-TREE" not in p_src

        p_hourly = plan(
            "SELECT " + hour_sql + " AS hour, model_id, COUNT(*), "
            "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
            "COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0), "
            "COALESCE(SUM(reasoning_tokens), 0) "
            "FROM usage_event WHERE date = ? GROUP BY hour, model_id",
            ("2026-12-19",),
        )
        assert "COVERING INDEX idx_usage_event_date_hourly" in p_hourly

        p_count = plan(
            "SELECT date, COUNT(*) FROM usage_event WHERE date BETWEEN ? AND ? GROUP BY date",
            ("2026-12-18", "2026-12-19"),
        )
        assert "idx_usage_event_date" in p_count
    finally:
        conn.close()


def test_query_hourly_aggregates_in_sql_not_python(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        usage_store.upsert_events(conn, "m1", [
            _ev("a", _utc8(2026, 12, 19, 9, 15), model="claude-opus-5-5",
                input_tokens=100, output_tokens=10),
            _ev("b", _utc8(2026, 12, 19, 9, 45), model="opus-alias",
                input_tokens=50, output_tokens=0),
        ])
        conn.commit()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        usage_store.query_hourly(
            conn, "2026-12-19",
            {"claude-opus-5-5": "Opus", "opus-alias": "Opus"},
        )
        sql = "\n".join(statements).upper()
        assert "GROUP BY" in sql
        assert "SUM(INPUT_TOKENS)" in sql
        assert "COUNT(*)" in sql
    finally:
        conn.close()


def test_query_hourly_utc8_midnight_and_hour_boundaries(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        before_midnight = _utc8(2026, 12, 18, 23, 59, 59) + 999
        at_midnight = _utc8(2026, 12, 19, 0, 0, 0)
        late = _utc8(2026, 12, 19, 23, 59, 59) + 999
        next_midnight = _utc8(2026, 12, 20, 0, 0, 0)
        usage_store.upsert_events(conn, "m1", [
            _ev("prev", before_midnight, input_tokens=1, output_tokens=0),
            _ev("mid", at_midnight, input_tokens=2, output_tokens=0),
            _ev("late", late, input_tokens=4, output_tokens=0),
            _ev("next", next_midnight, input_tokens=8, output_tokens=0),
            _ev("zero", 0, date="2026-12-19", input_tokens=16, output_tokens=0),
        ])
        conn.commit()

        day = usage_store.query_hourly(conn, "2026-12-19", {})
        assert day["has_events"] is True
        assert day["event_count"] == 3
        by_hour = {h["hour"]: h for h in day["hours"]}
        assert by_hour[0]["total"] == 2 + 16  # midnight event + ts_ms == 0
        assert by_hour[23]["total"] == 4
        assert sum(h["total"] for h in day["hours"]) == 22

        prev = usage_store.query_hourly(conn, "2026-12-18", {})
        assert prev["event_count"] == 1
        assert prev["hours"][23]["total"] == 1
        assert prev["hours"][0]["total"] == 0

        nxt = usage_store.query_hourly(conn, "2026-12-20", {})
        assert nxt["event_count"] == 1
        assert nxt["hours"][0]["total"] == 8
    finally:
        conn.close()


def test_event_hour_sql_maps_null_and_non_positive_ts_to_hour_zero(tmp_path):
    """`_EVENT_HOUR_SQL` defensively buckets NULL / negative timestamps into
    hour 0 (matching `query_event_list` and ts_ms == 0), even though the write
    path rejects negative ts_ms."""
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        sql = usage_store._EVENT_HOUR_SQL
        for ts in (None, 0, -1, -86400000):
            hour = conn.execute(
                f"SELECT {sql} FROM (SELECT ? AS ts_ms)", (ts,)
            ).fetchone()[0]
            assert hour == 0
        ts9 = _utc8(2026, 12, 19, 9, 30)
        assert conn.execute(
            f"SELECT {sql} FROM (SELECT ? AS ts_ms)", (ts9,)
        ).fetchone()[0] == 9
    finally:
        conn.close()


def test_query_hourly_alias_merge_multi_source_and_token_breakdown(tmp_path):
    db = _fresh_store(tmp_path)
    conn = sqlite3.connect(db)
    try:
        ts9 = _utc8(2026, 12, 19, 9, 30)
        ts10 = _utc8(2026, 12, 19, 10, 0)
        usage_store.upsert_events(conn, "m1", [
            _ev("a", ts9, model="claude-opus-5-5", input_tokens=100, output_tokens=10,
                cache_read_tokens=20, cache_write_tokens=3, reasoning_tokens=1),
            _ev("b", ts9, model="opus-alias", input_tokens=50, output_tokens=0),
            _ev("tie", ts10, model="zeta", input_tokens=10, output_tokens=0),
        ])
        usage_store.upsert_events(conn, "m2", [
            _ev("c", ts9, model="glm-5.2", input_tokens=1, output_tokens=1),
            _ev("d", ts10, model="alpha", input_tokens=10, output_tokens=0),
        ])
        conn.commit()
        alias = {"claude-opus-5-5": "Opus", "opus-alias": "Opus"}

        both = usage_store.query_hourly(conn, "2026-12-19", alias)
        h9 = both["hours"][9]
        assert h9["total"] == 100 + 10 + 20 + 3 + 1 + 50 + 1 + 1
        assert [m["label"] for m in h9["models"]] == ["Opus", "glm-5.2"]
        opus = h9["models"][0]
        assert opus["raw_ids"] == ["claude-opus-5-5", "opus-alias"]
        assert (
            opus["input_tokens"], opus["output_tokens"],
            opus["cache_read_tokens"], opus["cache_write_tokens"],
            opus["reasoning_tokens"], opus["total"],
        ) == (150, 10, 20, 3, 1, 184)
        # hour 10: equal totals sort by label
        assert [m["label"] for m in both["hours"][10]["models"]] == ["alpha", "zeta"]

        only_m1 = usage_store.query_hourly(conn, "2026-12-19", alias, source_id="m1")
        assert only_m1["event_count"] == 3
        assert {m["label"] for m in only_m1["hours"][9]["models"]} == {"Opus"}
        assert only_m1["hours"][10]["total"] == 10

        no_m1 = usage_store.query_hourly(
            conn, "2026-12-19", alias, exclude_source_ids=["m1"]
        )
        assert no_m1["event_count"] == 2
        assert no_m1["hours"][9]["models"][0]["label"] == "glm-5.2"
        assert no_m1["hours"][10]["models"][0]["label"] == "alpha"

        none = usage_store.query_hourly(
            conn, "2026-12-19", alias, exclude_source_ids=["m1", "m2"]
        )
        assert none["has_events"] is False and none["event_count"] == 0
        assert all(h["total"] == 0 and h["models"] == [] for h in none["hours"])
    finally:
        conn.close()


# ── admin event coverage endpoint ─────────────────────────────


def test_coverage_endpoint_requires_admin(usage_db):
    seed_admin_password(usage_db)
    client = TestClient(web.app)
    assert client.get("/api/admin/usage/events/coverage").status_code == 401


def test_coverage_summary_and_daily_detail(usage_db, admin_client):
    client = admin_client
    day17, day18, day19 = "2026-12-17", "2026-12-18", "2026-12-19"

    # m1: legacy-only day17, backfilled day18 (legacy -> archive + events),
    # events-only day19.
    r = client.post("/api/usage/report", json={
        "source_id": "m1", "reported_at": day17,
        "points": [{"date": day17, "model_id": "model-a",
                    "input_tokens": 100, "output_tokens": 50}],
    })
    assert r.status_code == 200
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": day18, "model_id": "model-a",
                    "input_tokens": 1000, "output_tokens": 500}],
    })
    r = client.post("/api/usage/events", json={
        "source_id": "m1", "batch_id": "batch-m1-day18",
        "events": [
            _ev("e1", _utc8(2026, 12, 18, 9), model="model-a",
                input_tokens=10, output_tokens=5, cache_read_tokens=2,
                cache_write_tokens=1, reasoning_tokens=3),
            _ev("e2", _utc8(2026, 12, 18, 10), model="model-b",
                input_tokens=20, output_tokens=7),
        ],
    })
    assert r.status_code == 200
    r = client.post("/api/usage/events", json={
        "source_id": "m1", "batch_id": "batch-m1-day19",
        "events": [_ev("e3", _utc8(2026, 12, 19, 11), model="model-a",
                       input_tokens=7, output_tokens=3)],
    })
    assert r.status_code == 200
    assert client.put("/api/admin/usage-sources/label", json={
        "source_id": "m1", "label": "MacBook",
    }).status_code == 200

    # m2: events-only day19
    client.post("/api/usage/events", json={
        "source_id": "m2", "batch_id": "batch-m2-day19",
        "events": [_ev("e4", _utc8(2026, 12, 19, 12), model="model-c",
                       input_tokens=5, output_tokens=5)],
    })

    resp = client.get("/api/admin/usage/events/coverage")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_id"] is None
    assert body["days"] == []
    assert [s["source_id"] for s in body["sources"]] == ["m1", "m2"]
    m1, m2 = body["sources"]

    assert m1 == {
        "source_id": "m1",
        "label": "MacBook",
        "legacy_days": 1,
        "events_days": 2,
        "total_events": 3,
        "first_event_date": day18,
        "last_event_date": day19,
        "archived_rows": 1,
        "archived_days": 1,
        "frozen_before": day17,
        "batch_count": 2,
        "last_batch_at": m1["last_batch_at"],
        "last_batch_id": "batch-m1-day19",
    }
    assert m1["last_batch_at"] is not None
    assert m2["source_id"] == "m2"
    assert m2["label"] is None
    assert m2["legacy_days"] == 0
    assert m2["events_days"] == 1
    assert m2["total_events"] == 1
    assert m2["first_event_date"] == day19
    assert m2["last_event_date"] == day19
    assert m2["archived_rows"] == 0
    assert m2["archived_days"] == 0
    assert m2["frozen_before"] is None
    assert m2["batch_count"] == 1
    assert m2["last_batch_id"] == "batch-m2-day19"

    detail = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "m1"}
    ).json()
    assert detail["source_id"] == "m1"
    assert detail["sources"] == [m1]
    assert detail["days"] == [
        {
            "date": day17, "origin": "legacy", "event_count": 0,
            "archived_rows": 0,
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 150,
        },
        {
            "date": day18, "origin": "mixed", "event_count": 2,
            "archived_rows": 1,
            "input_tokens": 30, "output_tokens": 12,
            "cache_read_tokens": 2, "cache_write_tokens": 1,
            "reasoning_tokens": 3, "total_tokens": 48,
        },
        {
            "date": day19, "origin": "events", "event_count": 1,
            "archived_rows": 0,
            "input_tokens": 7, "output_tokens": 3,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 10,
        },
    ]

    detail_m2 = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "m2"}
    ).json()
    assert detail_m2["sources"] == [m2]
    assert detail_m2["days"] == [
        {
            "date": day19, "origin": "events", "event_count": 1,
            "archived_rows": 0,
            "input_tokens": 5, "output_tokens": 5,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 10,
        },
    ]

    assert client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "ghost"}
    ).status_code == 404
    # empty source_id behaves like no filter
    all_again = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": ""}
    ).json()
    assert [s["source_id"] for s in all_again["sources"]] == ["m1", "m2"]
    assert all_again["days"] == []


def test_coverage_reflects_rollback(usage_db, admin_client):
    client = admin_client
    day = "2026-12-18"
    client.post("/api/usage/report", json={
        "source_id": "m1",
        "points": [{"date": day, "model_id": "model-a",
                    "input_tokens": 100, "output_tokens": 50}],
    })
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", _utc8(2026, 12, 18, 9), model="model-a",
                       input_tokens=10, output_tokens=5)],
    })
    before = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "m1"}
    ).json()
    assert before["sources"][0]["events_days"] == 1
    assert before["sources"][0]["archived_rows"] == 1
    assert before["days"][0]["origin"] == "mixed"

    rb = client.post("/api/admin/usage/events/rollback", json={
        "source_id": "m1", "dates": [day],
    })
    assert rb.status_code == 200
    assert rb.json() == {
        "ok": True,
        "deleted_events": 1,
        "affected_dates": [day],
        "restored_points": 1,
        "deleted_event_points": 1,
    }

    after = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "m1"}
    ).json()
    assert after["sources"][0]["legacy_days"] == 1
    assert after["sources"][0]["events_days"] == 0
    assert after["sources"][0]["total_events"] == 0
    assert after["sources"][0]["first_event_date"] is None
    assert after["sources"][0]["last_event_date"] is None
    assert after["sources"][0]["archived_rows"] == 0
    assert after["days"] == [
        {
            "date": day, "origin": "legacy", "event_count": 0,
            "archived_rows": 0,
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "total_tokens": 150,
        },
    ]


def test_coverage_source_id_whitespace_handling(usage_db, admin_client):
    """Blank/whitespace-only `source_id` means no filter, but a real source id
    with leading/trailing spaces is preserved verbatim instead of stripped."""
    client = admin_client
    spaced_id = " laptop m1 "
    day = "2026-12-18"
    r = client.post("/api/usage/report", json={
        "source_id": spaced_id,
        "points": [{"date": day, "model_id": "model-a",
                    "input_tokens": 10, "output_tokens": 5}],
    })
    assert r.status_code == 200

    exact = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": spaced_id}
    )
    assert exact.status_code == 200
    body = exact.json()
    assert body["source_id"] == spaced_id
    assert [s["source_id"] for s in body["sources"]] == [spaced_id]
    assert body["sources"][0]["legacy_days"] == 1
    assert len(body["days"]) == 1
    assert body["days"][0]["date"] == day

    # Whitespace-only still behaves like no filter.
    blank = client.get(
        "/api/admin/usage/events/coverage", params={"source_id": "   "}
    )
    assert blank.status_code == 200
    blank_body = blank.json()
    assert blank_body["source_id"] is None
    assert blank_body["days"] == []
    assert [s["source_id"] for s in blank_body["sources"]] == [spaced_id]

    # The old stripping behavior would miss the real source and 404.
    stripped = client.get(
        "/api/admin/usage/events/coverage",
        params={"source_id": spaced_id.strip()},
    )
    assert stripped.status_code == 404


def test_report_usage_dropped_log_mentions_event_backed_days(usage_db, caplog):
    client = TestClient(web.app)
    day = "2026-12-19"
    client.post("/api/usage/events", json={
        "source_id": "m1",
        "events": [_ev("e1", _utc8(2026, 12, 19, 10))],
    })
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="ai_plan_insight.web"):
        r = client.post("/api/usage/report", json={
            "source_id": "m1",
            "points": [{"date": day, "model_id": "glm-5.2",
                        "input_tokens": 1, "output_tokens": 0}],
        })
    assert r.json()["dropped"] == 1
    messages = [
        rec.getMessage() for rec in caplog.records
        if rec.name == "ai_plan_insight.web"
    ]
    assert any(
        "dropped 1 point(s)" in m and "frozen or event-backed" in m
        for m in messages
    ), messages
