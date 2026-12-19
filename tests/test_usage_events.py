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
