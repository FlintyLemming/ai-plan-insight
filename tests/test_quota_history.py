import sqlite3
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from ai_plan_insight import provider_v2_store, quota_history
from ai_plan_insight.api_schemas import LimitResponse, UsageResponse
from ai_plan_insight.models import WEEK_SECONDS

NOW = datetime.fromisoformat("2026-12-04T16:30:00+08:00")
RESET = "2026-12-08T00:00:00+08:00"


@pytest.fixture
def db(tmp_path):
    conn = sqlite3.connect(tmp_path / "usage.db")
    provider_v2_store.init_v2_schema(conn)
    yield conn
    conn.close()


def weekly(used, **changes):
    values = dict(
        duration=7, time_unit="天", limit="100", used=str(used),
        remaining=str(100 - float(used)), reset_time=RESET,
        window_seconds=WEEK_SECONDS,
    )
    values.update(changes)
    return LimitResponse(**values)


def sample(db, at, used, instance="claude", type_name="claude", mode="push", **changes):
    limit = weekly(used, **changes)
    provider_v2_store.upsert_v2_snapshot(
        db, instance, type_name, mode, "test", UsageResponse(provider="test", limits=[limit]), now=at,
    )
    db.commit()
    return limit


def summary(db, limit, now=NOW, instance="claude", type_name="claude", mode="push"):
    return quota_history.daily_usage(
        db, instance, type_name, mode, [limit], now,
    )[quota_history.window_key(limit)]


def test_history_appends_while_latest_snapshot_is_replaced(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    latest = sample(db, NOW.isoformat(), 62)
    assert db.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM provider_v2_snapshot").fetchone()[0] == 1
    result = summary(db, latest)
    assert result.status == "ok"
    assert result.percent == result.segment_percent == 16
    assert result.used == 16
    assert not result.estimated
    assert result.date == "2026-12-04"
    assert result.updated_at == NOW.isoformat()


def test_retains_48_hours_and_prunes_older_samples(db):
    for hours in [49, 48, 26, 25, 0]:
        sample(db, (NOW - timedelta(hours=hours)).isoformat(), 30)
    rows = db.execute("SELECT recorded_at FROM provider_quota_history ORDER BY recorded_at").fetchall()
    assert len(rows) == 4
    assert rows[0][0] == (NOW - timedelta(hours=48)).timestamp()


def test_errors_do_not_create_samples_and_duplicate_timestamps_are_idempotent(db):
    sample(db, NOW.isoformat(), 30)
    sample(db, NOW.isoformat(), 30)
    provider_v2_store.upsert_v2_snapshot(
        db, "claude", "claude", "push", "test", UsageResponse(provider="test", error="upstream failed"),
        now=(NOW + timedelta(minutes=1)).isoformat(),
    )
    assert db.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 1


@pytest.mark.parametrize("used,quota", [("nan", "100"), ("inf", "100"), ("-1", "100"), ("1", "0"), ("1", "inf")])
def test_invalid_upstream_numbers_do_not_enter_history(db, used, quota):
    sample(db, NOW.isoformat(), used, limit=quota)
    assert db.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 0


def test_beijing_midnight_not_utc_or_client_timezone(db):
    sample(db, "2026-12-03T15:59:30+00:00", 46)
    current = sample(db, "2026-12-04T08:30:00+00:00", 62)
    result = summary(db, current, now=NOW.astimezone(quota_history.timezone.utc))
    assert result.percent == 16
    assert result.estimated
    assert result.baseline_at == "2026-12-03T23:59:30+08:00"
    assert result.date == "2026-12-04"


def test_missing_and_partial_history_do_not_claim_zero_today(db):
    first = sample(db, "2026-12-04T10:20:00+08:00", 54)
    result = summary(db, first)
    assert result.status == "unavailable"
    assert result.percent is None
    current = sample(db, NOW.isoformat(), 62)
    result = summary(db, current)
    assert result.status == "partial"
    assert result.reason == "missing_baseline"
    assert result.percent == result.segment_percent == 8


def test_midnight_snapshot_with_no_change_really_is_zero(db):
    sample(db, "2026-12-04T00:00:00+08:00", 62)
    current = sample(db, NOW.isoformat(), 62)
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == 0


def test_ancient_midnight_baseline_is_not_treated_as_current(db):
    sample(db, "2026-12-03T20:00:00+08:00", 20)
    sample(db, "2026-12-04T10:20:00+08:00", 50)
    current = sample(db, NOW.isoformat(), 54)
    result = summary(db, current)
    assert result.status == "partial"
    assert result.percent == 4


def test_reset_sums_observed_cycles_but_stripes_only_current_cycle(db):
    old_reset = "2026-12-04T09:00:00+08:00"
    new_reset = "2026-12-11T09:00:00+08:00"
    sample(db, "2026-12-04T00:00:00+08:00", 10, reset_time=old_reset)
    sample(db, "2026-12-04T08:59:30+08:00", 18, reset_time=old_reset)
    current = sample(db, NOW.isoformat(), 9, reset_time=new_reset)
    result = summary(db, current)
    assert result.status == "partial"
    assert result.reason == "reset"
    assert result.reset
    assert result.percent == 17
    assert result.segment_percent == 9


def test_midnight_reset_does_not_include_yesterday(db):
    sample(db, "2026-12-03T23:59:30+08:00", 92, reset_time="2026-12-04T00:00:00+08:00")
    current = sample(db, NOW.isoformat(), 12, reset_time="2026-12-11T00:00:00+08:00")
    result = summary(db, current)
    assert result.status == "ok"
    assert not result.estimated
    assert result.percent == result.segment_percent == 12


def test_reset_before_midnight_does_not_attribute_its_full_usage_to_today(db):
    sample(db, "2026-12-03T23:40:00+08:00", 92, reset_time="2026-12-03T23:50:00+08:00")
    sample(db, "2026-12-04T00:10:00+08:00", 5, reset_time="2026-12-10T23:50:00+08:00")
    current = sample(db, NOW.isoformat(), 12, reset_time="2026-12-10T23:50:00+08:00")
    result = summary(db, current)
    assert result.status == "partial"
    assert result.percent == 7


def test_initial_sample_in_cycle_started_today_is_a_known_lower_bound(db):
    current = sample(db, NOW.isoformat(), 9, reset_time="2026-12-11T09:00:00+08:00")
    result = summary(db, current)
    assert result.status == "partial"
    assert result.percent == result.segment_percent == 9
    assert result.reset


def test_first_sample_in_cycle_starting_exactly_midnight_is_complete(db):
    current = sample(db, NOW.isoformat(), 9, reset_time="2026-12-11T00:00:00+08:00")
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == 9


@pytest.mark.parametrize("changes,reason", [
    ({"limit": "200"}, "quota_changed"),
    ({"reset_time": "2026-12-08T01:00:00+08:00"}, "window_changed"),
    ({"reset_time": None}, "window_changed"),
])
def test_incompatible_quota_or_window_change_is_unknown(db, changes, reason):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    current = sample(db, NOW.isoformat(), 62, **changes)
    result = summary(db, current)
    assert result.status == "unavailable"
    assert result.reason == reason
    assert result.percent is None


def test_counter_decrease_is_not_silently_clipped_to_zero(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    current = sample(db, NOW.isoformat(), 30)
    result = summary(db, current)
    assert result.status == "unavailable"
    assert result.reason == "counter_decreased"


def test_stale_same_day_data_reports_actual_sample_time(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    current = sample(db, "2026-12-04T12:00:00+08:00", 60)
    result = summary(db, current)
    assert result.percent == 14
    assert result.reason == "stale"
    assert result.updated_at == "2026-12-04T12:00:00+08:00"


def test_crossing_midnight_without_a_new_sample_does_not_reuse_yesterday(db):
    current = sample(db, "2026-12-03T23:59:00+08:00", 46)
    result = summary(db, current, now=datetime.fromisoformat("2026-12-04T00:05:00+08:00"))
    assert result.status == "unavailable"
    assert result.reason == "stale"
    assert result.percent is None


def test_unpersisted_current_value_does_not_use_an_old_history_result(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    sample(db, NOW.isoformat(), 60)
    result = summary(db, weekly(62))
    assert result.status == "unavailable"
    assert result.reason == "storage_unavailable"


def test_today_is_recomputed_instead_of_persisting_yesterdays_delta(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46)
    current = sample(db, NOW.isoformat(), 62)
    tomorrow = datetime.fromisoformat("2026-12-05T00:01:00+08:00")
    assert summary(db, current, now=tomorrow).percent is None


def test_sub2api_weekly_amount_and_percentage_are_separate(db):
    changes = dict(type_name="sub2api", mode="fetch", time_unit="周 (USD)", limit="200", reset_time=None, window_seconds=None)
    sample(db, "2026-12-04T00:00:00+08:00", 103.2, **changes)
    current = sample(db, NOW.isoformat(), 116, **changes)
    result = summary(db, current, type_name="sub2api", mode="fetch")
    assert result.used == 12.8
    assert result.percent == result.segment_percent == 6.4


def test_sub2api_decrease_without_reset_metadata_remains_unknown(db):
    changes = dict(type_name="sub2api", mode="fetch", time_unit="周 (USD)", limit="200", reset_time=None, window_seconds=None)
    sample(db, "2026-12-04T00:00:00+08:00", 103.2, **changes)
    current = sample(db, NOW.isoformat(), 9, **changes)
    assert summary(db, current, type_name="sub2api", mode="fetch").reason == "counter_decreased"


def test_instances_types_and_modes_are_isolated(db):
    sample(db, "2026-12-04T00:00:00+08:00", 46, instance="other")
    sample(db, "2026-12-04T00:00:00+08:00", 46, type_name="bigmodel")
    sample(db, "2026-12-04T00:00:00+08:00", 46, mode="fetch")
    current = sample(db, NOW.isoformat(), 62)
    assert summary(db, current).status == "unavailable"


def test_window_order_does_not_change_identity(db):
    gemini = weekly(10, duration=1, time_unit="Gemini 模型 · 周", limit_type="PERCENT")
    claude = weekly(30, duration=1, time_unit="Claude 模型 · 周", limit_type="PERCENT")
    for at, limits in [
        ("2026-12-04T00:00:00+08:00", [gemini, claude]),
        (NOW.isoformat(), [claude.model_copy(update={"used": "45"}), gemini.model_copy(update={"used": "12"})]),
    ]:
        provider_v2_store.upsert_v2_snapshot(db, "ag", "antigravity", "push", "test", UsageResponse(provider="test", limits=limits), now=at)
    results = quota_history.daily_usage(db, "ag", "antigravity", "push", limits, NOW)
    assert results[quota_history.window_key(gemini)].percent == 2
    assert results[quota_history.window_key(claude)].percent == 15


@pytest.mark.parametrize("type_name,changes,expected", [
    ("claude", {}, True),
    ("claude", {"time_unit": "天（Fable）", "window_seconds": None}, False),
    ("antigravity", {"time_unit": "Gemini 模型 · 周"}, True),
    ("antigravity", {"time_unit": "Claude 模型 · 周"}, True),
    ("antigravity", {"time_unit": "Other 模型 · 周"}, False),
    ("bigmodel", {"duration": 1, "time_unit": "week"}, True),
    ("bigmodel_international", {"duration": 1, "time_unit": "week"}, True),
    ("grok", {}, False),
    ("kimi", {}, False),
    ("sub2api", {"time_unit": "周 (USD)", "window_seconds": None}, True),
    ("sub2api", {"duration": 0, "time_unit": "USD"}, False),
    ("sub2api", {"duration": 30, "time_unit": "月 (USD)"}, False),
])
def test_only_requested_windows_are_annotated(type_name, changes, expected):
    assert quota_history.supports_daily_usage(type_name, weekly(10, **changes)) is expected


def test_reset_lower_bound_excludes_uncertain_midnight_increment(db):
    old_reset = "2026-12-04T09:00:00+08:00"
    sample(db, "2026-12-03T23:59:30+08:00", 10, reset_time=old_reset)
    sample(db, "2026-12-04T00:00:30+08:00", 15, reset_time=old_reset)
    sample(db, "2026-12-04T08:59:30+08:00", 18, reset_time=old_reset)
    current = sample(db, NOW.isoformat(), 9, reset_time="2026-12-11T09:00:00+08:00")
    result = summary(db, current)
    assert result.status == "partial"
    assert result.percent == 12
    assert result.segment_percent == 9
    assert not result.estimated


def test_expired_window_with_one_midnight_sample_is_unavailable(db):
    current = sample(db, "2026-12-04T00:00:00+08:00", 92, reset_time="2026-12-03T23:00:00+08:00")
    assert summary(db, current).reason == "stale"
    assert summary(db, current).percent is None


def test_unlimited_sub2api_week_is_not_a_percentage_quota():
    limit = weekly(0, limit="0", time_unit="周 (USD)", reset_time=None, window_seconds=None)
    assert not quota_history.supports_daily_usage("sub2api", limit)


def test_claude_weekly_push_keeps_fractional_consumption(db):
    from ai_plan_insight.api_schemas import ClaudePushRequest
    from ai_plan_insight.provider_registry import convert_push_payload

    for at, value in [("2026-12-04T00:00:00+08:00", 20), (NOW.isoformat(), 20.2)]:
        usage = convert_push_payload("claude", "claude", "test", ClaudePushRequest(
            seven_day={"utilization": value, "resets_at": RESET},
        ))
        provider_v2_store.upsert_v2_snapshot(db, "claude", "claude", "push", "test", usage, now=at)
    assert summary(db, usage.limits[0]).percent == 0.2


def test_history_survives_reopening_database(tmp_path):
    path = tmp_path / "persist.db"
    with sqlite3.connect(path) as conn:
        provider_v2_store.init_v2_schema(conn)
        sample(conn, "2026-12-04T00:00:00+08:00", 46)
        current = sample(conn, NOW.isoformat(), 62)
    with sqlite3.connect(path) as conn:
        assert summary(conn, current).percent == 16


def test_runtime_recomputes_daily_usage_and_does_not_mutate_snapshot(tmp_path):
    from ai_plan_insight.instance_config import V2Config
    from ai_plan_insight.provider_instances import V2RuntimeManager

    path = tmp_path / "runtime.db"
    with sqlite3.connect(path) as conn:
        provider_v2_store.init_v2_schema(conn)
        sample(conn, "2026-12-04T00:00:00+08:00", 46)
        sample(conn, NOW.isoformat(), 62)
    config = V2Config.model_validate({"providers": {"claude": {"type": "claude", "mode": "push", "label": "test"}}})
    manager = V2RuntimeManager(config, path)
    manager.restore_snapshots()
    with patch("ai_plan_insight.provider_instances.datetime") as clock:
        clock.now.return_value = NOW
        card = manager.get_usage_v2()[0]
    assert card["limits"][0]["daily_usage"]["percent"] == 16
    assert manager._pushed_results["claude"].limits[0].daily_usage is None


def test_disable_and_rename_preserve_history_but_source_changes_clear_it(tmp_path):
    from config_fixtures import seed_config
    from ai_plan_insight import config_store
    from ai_plan_insight.instance_config import V2Config
    from ai_plan_insight.provider_instances import V2RuntimeManager

    path = seed_config(tmp_path / "reload.db", {"claude": {"type": "claude", "mode": "push", "label": "old"}})
    with sqlite3.connect(path) as conn:
        sample(conn, NOW.isoformat(), 62)
    def config(type_name, label):
        return V2Config.model_validate({"providers": {"claude": {"type": type_name, "mode": "push", "label": label}}})
    manager = V2RuntimeManager(config("claude", "old"), path)
    with sqlite3.connect(path) as conn:
        config_store.update_instance(conn, "claude", config_store.InstanceRow(
            instance_id="claude", type="claude", mode="push", label="renamed", enabled=False,
        ))
    manager.reload(V2Config(providers={}))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 1
        config_store.update_instance(conn, "claude", config_store.InstanceRow(
            instance_id="claude", type="claude", mode="push", label="renamed",
        ))
    manager.reload(config("claude", "renamed"))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 1
        config_store.update_instance(conn, "claude", config_store.InstanceRow(
            instance_id="claude", type="antigravity", mode="push", label="renamed",
        ))
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM provider_v2_snapshot").fetchone()[0] == 0
    manager.reload(config("antigravity", "renamed"))
    assert manager.get_usage() == []


def test_identically_named_instances_use_their_own_history(tmp_path):
    from ai_plan_insight.instance_config import V2Config
    from ai_plan_insight.provider_instances import V2RuntimeManager

    path = tmp_path / "identical-labels.db"
    with sqlite3.connect(path) as conn:
        provider_v2_store.init_v2_schema(conn)
        for iid, baseline in [("first", 46), ("second", 60)]:
            sample(conn, "2026-12-04T00:00:00+08:00", baseline, instance=iid)
            sample(conn, NOW.isoformat(), 62, instance=iid)
    config = V2Config.model_validate({"providers": {
        iid: {"type": "claude", "mode": "push", "label": "identical"} for iid in ["first", "second"]
    }})
    manager = V2RuntimeManager(config, path)
    manager.restore_snapshots()
    with patch("ai_plan_insight.provider_instances.datetime") as clock:
        clock.now.return_value = NOW
        cards = manager.get_usage_v2()
    assert {card["instance_id"]: card["limits"][0]["daily_usage"]["percent"] for card in cards} == {"first": 16, "second": 2}


def test_reset_timestamp_drift_cannot_prove_a_midnight_zero(db):
    sample(db, "2026-12-03T23:59:00+08:00", 92, reset_time="2026-12-04T00:00:00+08:00")
    current = sample(db, NOW.isoformat(), 12, reset_time="2026-12-10T23:59:30+08:00")
    result = summary(db, current)
    assert result.status == "unavailable"
    assert result.reason == "missing_baseline"
    assert result.percent is None


def test_sub_second_reset_jitter_keeps_the_same_window(db):
    # Claude's weekly resets_at is recomputed per request and wobbles around 20:00.
    sample(db, "2026-12-03T23:57:59+08:00", 87, reset_time="2026-12-06T19:59:59.632500+08:00")
    sample(db, "2026-12-04T09:00:02+08:00", 87.5, reset_time="2026-12-06T20:00:00.313217+08:00")
    current = sample(db, NOW.isoformat(), 88, reset_time="2026-12-06T19:59:59.580597+08:00")
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == 1
    assert result.estimated
    assert result.reason is None


def test_reading_that_dips_and_recovers_counts_net_growth(db):
    sample(db, "2026-12-04T00:00:00+08:00", 10)
    sample(db, "2026-12-04T10:00:00+08:00", 12)
    sample(db, "2026-12-04T13:00:00+08:00", 11.5)
    current = sample(db, NOW.isoformat(), 13)
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == 3


def test_model_window_reset_lowering_the_weekly_total_still_counts_today(db):
    # Replays 2026-12-07: resetting Claude's Fable window took the weekly total
    # from 64 to 15 without moving its reset time.
    sample(db, "2026-12-04T00:00:00+08:00", 22)
    sample(db, "2026-12-04T13:41:00+08:00", 64)
    sample(db, "2026-12-04T13:46:00+08:00", 15)
    current = sample(db, NOW.isoformat(), 19)
    result = summary(db, current)
    assert result.status == "partial"
    assert result.reason == "reset"
    assert result.reset
    assert result.percent == 46  # 42 before the give-back plus 4 after it
    assert result.segment_percent == 4


def test_small_unrecovered_dip_is_a_recomputed_reading_not_a_give_back(db):
    sample(db, "2026-12-04T00:00:00+08:00", 10)
    sample(db, "2026-12-04T10:00:00+08:00", 12)
    sample(db, "2026-12-04T13:00:00+08:00", 11.5)
    current = sample(db, NOW.isoformat(), 11.4)
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == pytest.approx(1.4)


def test_large_dip_that_recovers_is_a_recomputed_reading_not_a_give_back(db):
    sample(db, "2026-12-04T00:00:00+08:00", 10)
    sample(db, "2026-12-04T10:00:00+08:00", 60)
    sample(db, "2026-12-04T13:00:00+08:00", 20)
    current = sample(db, NOW.isoformat(), 65)
    result = summary(db, current)
    assert result.status == "ok"
    assert result.percent == 55


def antigravity(db, at, used, reset):
    return sample(
        db, at, used, instance="ag", type_name="antigravity", duration=1,
        time_unit="Gemini 模型 · 周", limit_type="PERCENT", reset_time=reset,
    )


def ag_summary(db, limit, now=NOW):
    return summary(db, limit, now=now, instance="ag", type_name="antigravity")


def rolling(db, start, end, step=timedelta(minutes=5)):
    # Antigravity restamps an unused window's reset to now + 7 days.
    at = start
    while at <= end:
        antigravity(db, at.isoformat(), 0, (at + timedelta(days=7, seconds=-1)).isoformat())
        at += step


def test_antigravity_early_reset_counts_the_new_window_as_today(db):
    # Replays 2026-12-06: the Gemini week reset early, sat empty with a rolling
    # reset, started at first use (floored to the minute) and its reading dipped.
    old = "2026-12-06T14:05:38+08:00"
    antigravity(db, "2026-12-03T23:58:00+08:00", 79.45, old)
    antigravity(db, "2026-12-04T05:56:40+08:00", 79.45, old)
    rolling(db, datetime.fromisoformat("2026-12-04T06:01:41+08:00"), datetime.fromisoformat("2026-12-04T09:12:40+08:00"))
    week = "2026-12-11T09:16:00+08:00"
    for at, used in [("09:17:42", 0.41), ("10:33:06", 0.1), ("13:13:59", 0.56), ("15:59:55", 3.89)]:
        antigravity(db, f"2026-12-04T{at}+08:00", used, week)
    current = antigravity(db, NOW.isoformat(), 2.96, week)
    result = ag_summary(db, current)
    # The old week's use between 05:56:40 and the unannounced reset is unknown.
    assert result.status == "partial"
    assert result.reason == "reset"
    assert result.reset
    assert result.percent == result.segment_percent == 2.96


def test_antigravity_window_started_today_from_empty_is_exact(db):
    rolling(db, datetime.fromisoformat("2026-12-03T23:58:00+08:00"), datetime.fromisoformat("2026-12-04T09:13:00+08:00"))
    current = antigravity(db, NOW.isoformat(), 2.5, "2026-12-11T09:16:00+08:00")
    result = ag_summary(db, current)
    assert result.status == "ok"
    assert not result.estimated
    assert not result.reset
    assert result.percent == result.segment_percent == 2.5


def test_window_starting_long_before_the_previous_sample_is_unknown(db):
    sample(db, "2026-12-04T00:00:00+08:00", 10)
    sample(db, "2026-12-04T12:00:00+08:00", 12)
    # A window opened at 06:00 contradicts the 12:00 reading of the old one.
    current = sample(db, NOW.isoformat(), 30, reset_time="2026-12-11T06:00:00+08:00")
    result = summary(db, current)
    assert result.status == "unavailable"
    assert result.reason == "window_changed"


@pytest.mark.parametrize("operation", ["update", "import"])
def test_credentials_change_and_history_invalidation_commit_together(tmp_path, operation):
    from config_fixtures import seed_config
    from ai_plan_insight import config_store

    spec = {"type": "bigmodel", "mode": "fetch", "label": "test", "api_key": "old-key"}
    path = seed_config(tmp_path / "source.db", {"glm": spec})
    with sqlite3.connect(path) as conn:
        sample(conn, NOW.isoformat(), 46, instance="glm", type_name="bigmodel", mode="fetch")
    with pytest.raises(sqlite3.DatabaseError), sqlite3.connect(path) as conn:
        conn.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY
                            if action == sqlite3.SQLITE_DELETE and table == "provider_quota_history" else sqlite3.SQLITE_OK)
        if operation == "update":
            config_store.update_instance(conn, "glm", config_store.InstanceRow(
                instance_id="glm", type="bigmodel", mode="fetch", label="test", credentials={"api_key": "new-key"},
            ))
        else:
            config_store.import_config(conn, {"providers": {"glm": {**spec, "api_key": "new-key"}}})
    with sqlite3.connect(path) as conn:
        assert config_store.get_instance(conn, "glm").credentials["api_key"] == "old-key"
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 1
        config_store.import_config(conn, {"providers": {"glm": {**spec, "api_key": "new-key"}}})
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM provider_v2_snapshot").fetchone()[0] == 0


def test_credentials_change_discards_cached_usage(tmp_path):
    from config_fixtures import seed_config
    from ai_plan_insight import config_store
    from ai_plan_insight.instance_config import V2Config
    from ai_plan_insight.provider_instances import V2RuntimeManager

    spec = {"type": "bigmodel", "mode": "fetch", "label": "test", "api_key": "old-key"}
    path = seed_config(tmp_path / "cached-source.db", {"glm": spec})
    with sqlite3.connect(path) as conn:
        sample(conn, NOW.isoformat(), 46, instance="glm", type_name="bigmodel", mode="fetch")
    manager = V2RuntimeManager(V2Config.model_validate({"providers": {"glm": spec}}), path)
    manager.restore_snapshots()
    assert len(manager.get_usage()) == 1
    with sqlite3.connect(path) as conn:
        config_store.update_instance(conn, "glm", config_store.InstanceRow(
            instance_id="glm", type="bigmodel", mode="fetch", label="test", credentials={"api_key": "new-key"},
        ))
        assert conn.execute("SELECT COUNT(*) FROM provider_quota_history").fetchone()[0] == 0
    with patch("ai_plan_insight.provider_instances.asyncio.create_task", side_effect=lambda coro: coro.close()):
        manager.reload(V2Config.model_validate({"providers": {"glm": {**spec, "api_key": "new-key"}}}))
    assert manager.get_usage() == []
    assert manager._prev_results == {}


def test_config_import_preserves_unchanged_sources_and_cleans_removed_sources(tmp_path):
    from config_fixtures import seed_config
    from ai_plan_insight import config_store

    spec = {"type": "claude", "mode": "push", "label": "test"}
    path = seed_config(tmp_path / "import.db", {"claude": spec, "removed": {**spec, "label": "removed"}})
    with sqlite3.connect(path) as conn:
        sample(conn, NOW.isoformat(), 46)
        sample(conn, NOW.isoformat(), 46, instance="removed")
        config_store.import_config(conn, {"providers": {"claude": {**spec, "label": "new label", "enabled": False}}})
        assert conn.execute("SELECT instance_id FROM provider_quota_history").fetchall() == [("claude",)]
