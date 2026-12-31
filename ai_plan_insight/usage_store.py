"""SQLite-backed store for per-model token usage points.

All functions take an already-open `sqlite3.Connection`; the web layer owns
the DB path and opens a fresh connection per request. Storage always keeps
the raw `model_id`; aliasing to canonical labels happens at read time.

All dates are UTC+8 calendar days, matching the reporter agents.
"""
from __future__ import annotations

import functools
import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

UTC8 = timezone(timedelta(hours=8))


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Run the block inside an immediate write transaction.

    When the caller has not already opened a transaction, ``BEGIN IMMEDIATE``
    takes SQLite's write lock up front so read-then-write decisions (frozen
    watermark, event-backed dates, archive restore) cannot race a concurrent
    writer. Callers still own ``conn.commit()`` on success, matching the
    store's existing transaction contract; an exception rolls back only a
    transaction we started ourselves.
    """
    own_txn = not conn.in_transaction
    if own_txn:
        conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if own_txn and conn.in_transaction:
            conn.rollback()
        raise


def _write_txn(fn):
    """Decorator: wrap a ``(conn, ...)`` store write in ``_write_transaction``."""
    @functools.wraps(fn)
    def wrapper(conn: sqlite3.Connection, *args: Any, **kwargs: Any):
        with _write_transaction(conn):
            return fn(conn, *args, **kwargs)

    return wrapper


_CREATE_USAGE_POINT = """
CREATE TABLE IF NOT EXISTS usage_point (
    date                TEXT NOT NULL,
    source_id           TEXT NOT NULL,
    model_id            TEXT NOT NULL,
    input_tokens        INTEGER NOT NULL,
    output_tokens       INTEGER NOT NULL,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL,
    origin              TEXT NOT NULL DEFAULT 'legacy',
    PRIMARY KEY (date, source_id, model_id)
)
"""

_CREATE_USAGE_EVENT = """
CREATE TABLE IF NOT EXISTS usage_event (
    source_id           TEXT NOT NULL,
    event_key           TEXT NOT NULL,
    ts_ms               INTEGER NOT NULL,
    date                TEXT NOT NULL,
    client              TEXT NOT NULL DEFAULT '',
    model_id            TEXT NOT NULL,
    provider_id         TEXT,
    session_id          TEXT,
    input_tokens        INTEGER NOT NULL,
    output_tokens       INTEGER NOT NULL,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    message_count       INTEGER NOT NULL DEFAULT 1,
    cost_usd            REAL,
    agent_version       TEXT,
    tokscale_version    TEXT,
    agent_platform      TEXT,
    batch_id            TEXT,
    ingested_at         TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    PRIMARY KEY (source_id, event_key)
)
"""

_CREATE_USAGE_EVENT_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_usage_event_source_date "
    "ON usage_event (source_id, date)",
    "CREATE INDEX IF NOT EXISTS idx_usage_event_date ON usage_event (date)",
    # Event list ORDER BY ts_ms, event_key (no temp sort; covering for the
    # keyset columns), both across sources and scoped to one source.
    "CREATE INDEX IF NOT EXISTS idx_usage_event_date_ts_key "
    "ON usage_event (date, ts_ms, event_key)",
    "CREATE INDEX IF NOT EXISTS idx_usage_event_source_date_ts_key "
    "ON usage_event (source_id, date, ts_ms, event_key)",
    # Covering index for query_hourly's per-day SQL aggregation (and general
    # per-day token sums) so the scan never touches the main table.
    "CREATE INDEX IF NOT EXISTS idx_usage_event_date_hourly "
    "ON usage_event (date, model_id, ts_ms, input_tokens, output_tokens, "
    "cache_read_tokens, cache_write_tokens, reasoning_tokens)",
)

_CREATE_USAGE_POINT_ARCHIVE = """
CREATE TABLE IF NOT EXISTS usage_point_archive (
    date                TEXT NOT NULL,
    source_id           TEXT NOT NULL,
    model_id            TEXT NOT NULL,
    input_tokens        INTEGER NOT NULL,
    output_tokens       INTEGER NOT NULL,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens    INTEGER NOT NULL DEFAULT 0,
    updated_at          TEXT NOT NULL,
    archived_at         TEXT NOT NULL,
    reason              TEXT,
    PRIMARY KEY (date, source_id, model_id)
)
"""

_CREATE_USAGE_EVENT_BATCH = """
CREATE TABLE IF NOT EXISTS usage_event_batch (
    batch_id            TEXT PRIMARY KEY,
    source_id           TEXT NOT NULL,
    received_at         TEXT NOT NULL,
    event_count         INTEGER NOT NULL,
    inserted            INTEGER NOT NULL,
    updated             INTEGER NOT NULL,
    unchanged           INTEGER NOT NULL,
    dates               TEXT NOT NULL
)
"""

_CREATE_SOURCE = """
CREATE TABLE IF NOT EXISTS source (
    source_id          TEXT PRIMARY KEY,
    label              TEXT,
    last_seen          TEXT,
    frozen_before      TEXT,
    auth_valid         INTEGER NOT NULL DEFAULT 0,
    last_auth_at       TEXT,
    stale_dismissed_at TEXT,
    hidden_at          TEXT,
    last_ip            TEXT,
    agent_version      TEXT,
    tokscale_version   TEXT,
    agent_platform     TEXT
)
"""

def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables (idempotent) and enable WAL.

    Also back-fills columns added after the initial schema: `source.frozen_before`,
    `source.auth_valid`, `source.last_auth_at`, `source.stale_dismissed_at`,
    `source.hidden_at`, `source.last_ip`, `source.agent_version`,
    `source.tokscale_version`, `source.agent_platform`, and the three
    token-breakdown columns on `usage_point` (cache_read_tokens,
    cache_write_tokens, reasoning_tokens). Each is added via ALTER TABLE only
    if absent, so existing databases upgrade in place without a manual migration.
    """
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(_CREATE_USAGE_POINT)
    conn.execute(_CREATE_USAGE_EVENT)
    for stmt in _CREATE_USAGE_EVENT_INDEXES:
        conn.execute(stmt)
    conn.execute(_CREATE_USAGE_POINT_ARCHIVE)
    conn.execute(_CREATE_USAGE_EVENT_BATCH)
    conn.execute(_CREATE_SOURCE)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(source)")}
    if "frozen_before" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN frozen_before TEXT")
    if "auth_valid" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN auth_valid INTEGER NOT NULL DEFAULT 0")
    if "last_auth_at" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN last_auth_at TEXT")
    if "stale_dismissed_at" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN stale_dismissed_at TEXT")
    if "hidden_at" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN hidden_at TEXT")
    if "last_ip" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN last_ip TEXT")
    if "agent_version" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN agent_version TEXT")
    if "tokscale_version" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN tokscale_version TEXT")
    if "agent_platform" not in cols:
        conn.execute("ALTER TABLE source ADD COLUMN agent_platform TEXT")
    usage_cols = {row[1] for row in conn.execute("PRAGMA table_info(usage_point)")}
    for col in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
        if col not in usage_cols:
            conn.execute(
                f"ALTER TABLE usage_point ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"
            )
    if "origin" not in usage_cols:
        conn.execute(
            "ALTER TABLE usage_point ADD COLUMN origin TEXT NOT NULL DEFAULT 'legacy'"
        )
    conn.commit()


def init_db(path: Path) -> None:
    """Open `path`, create the schema, close. Called once at startup."""
    conn = sqlite3.connect(path)
    try:
        init_schema(conn)
    finally:
        conn.close()


@_write_txn
def upsert_points(
    conn: sqlite3.Connection,
    source_id: str,
    points: Iterable[Mapping[str, Any]],
    reported_at: str | None = None,
    now: str | None = None,
    last_ip: str | None = None,
    agent_version: str | None = None,
    tokscale_version: str | None = None,
    agent_platform: str | None = None,
) -> tuple[int, int]:
    """Apply one snapshot payload for one source in the caller's transaction.

    `points` items are mappings with keys: date, model_id, input_tokens,
    output_tokens, and optionally cache_read_tokens, cache_write_tokens,
    reasoning_tokens (default 0, so older agents omitting them still work).
    Per-source freeze rule: points dated before the source's
    `frozen_before` watermark are dropped (those days are immutable). For each
    still-mutable date the payload covers, existing rows are replaced
    wholesale (delete-then-insert), so a model that vanished from a mutable
    day locally also vanishes here. After the payload lands the watermark
    advances to `reported_at` — clamped to today (UTC+8) so a skewed clock
    cannot freeze days that have not happened yet, and never moving backwards
    so a replayed older payload cannot unfreeze anything.

    Returns (written, dropped). The caller is responsible for `conn.commit()`.

    A date that is event-backed (has any `usage_event` rows for this source)
    ignores legacy daily points entirely: they count as dropped and the
    event-derived `usage_point` rows for that day are left untouched.
    """
    ts = now or datetime.now(UTC8).isoformat()
    row = conn.execute(
        "SELECT frozen_before FROM source WHERE source_id = ?", (source_id,)
    ).fetchone()
    frozen_before = row[0] if row else None

    by_date: dict[str, list[Mapping[str, Any]]] = {}
    dropped = 0
    for p in points:
        # ISO dates compare correctly as strings
        if frozen_before is not None and p["date"] < frozen_before:
            dropped += 1
        else:
            by_date.setdefault(p["date"], []).append(p)

    event_dates = _dates_with_events(conn, source_id, list(by_date))
    for d in event_dates:
        dropped += len(by_date.pop(d))

    written = 0
    for d, day_points in by_date.items():
        conn.execute(
            "DELETE FROM usage_point WHERE date = ? AND source_id = ?",
            (d, source_id),
        )
        for p in day_points:
            conn.execute(
                "INSERT INTO usage_point "
                "(date, source_id, model_id, input_tokens, output_tokens, "
                " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
                " updated_at, origin) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy') "
                "ON CONFLICT(date, source_id, model_id) DO UPDATE SET "
                "input_tokens=excluded.input_tokens, "
                "output_tokens=excluded.output_tokens, "
                "cache_read_tokens=excluded.cache_read_tokens, "
                "cache_write_tokens=excluded.cache_write_tokens, "
                "reasoning_tokens=excluded.reasoning_tokens, "
                "updated_at=excluded.updated_at, "
                "origin='legacy'",
                (
                    d,
                    source_id,
                    p["model_id"],
                    p["input_tokens"],
                    p["output_tokens"],
                    p.get("cache_read_tokens", 0),
                    p.get("cache_write_tokens", 0),
                    p.get("reasoning_tokens", 0),
                    ts,
                ),
            )
            written += 1

    new_frozen = frozen_before
    if reported_at is not None:
        effective = min(reported_at, datetime.now(UTC8).strftime("%Y-%m-%d"))
        if new_frozen is None or effective > new_frozen:
            new_frozen = effective
    clean_ip = (last_ip or "").strip() or None
    clean_agent_version = (agent_version or "").strip()[:64] or None
    clean_tokscale_version = (tokscale_version or "").strip()[:64] or None
    clean_agent_platform = (agent_platform or "").strip()[:64] or None
    # A fresh report also re-arms the stale alert and auto-unhides a retired
    # device if it unexpectedly starts reporting again.
    conn.execute(
        "INSERT INTO source "
        "(source_id, last_seen, frozen_before, last_ip, "
        " agent_version, tokscale_version, agent_platform) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET "
        "last_seen=excluded.last_seen, "
        "frozen_before=excluded.frozen_before, "
        "last_ip=COALESCE(excluded.last_ip, source.last_ip), "
        "agent_version=COALESCE(excluded.agent_version, source.agent_version), "
        "tokscale_version=COALESCE(excluded.tokscale_version, source.tokscale_version), "
        "agent_platform=COALESCE(excluded.agent_platform, source.agent_platform), "
        "stale_dismissed_at=NULL, "
        "hidden_at=NULL",
        (
            source_id,
            ts,
            new_frozen,
            clean_ip,
            clean_agent_version,
            clean_tokscale_version,
            clean_agent_platform,
        ),
    )
    return written, dropped


# ── per-message usage events ──────────────────────────────────

_TOKEN_COLS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
)

# Event fields compared to tell an idempotent re-send (unchanged) from a real
# update. Batch-level metadata (agent/tokscale versions, batch_id) is stored
# per row but not part of the comparison, so replaying the same event without
# its original headers still counts as unchanged.
_EVENT_STATE_KEYS = (
    "ts_ms",
    "date",
    "client",
    "model_id",
    "provider_id",
    "session_id",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "reasoning_tokens",
    "message_count",
    "cost_usd",
)

_EVENT_SELECT_COLS = (
    "event_key, ts_ms, date, client, model_id, provider_id, session_id, "
    "input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
    "reasoning_tokens, message_count, cost_usd"
)

_KEY_CHUNK = 400


def event_bucket_date(ts_ms: int, fallback_date: str | None = None) -> str:
    """Resolve an event's UTC+8 calendar day.

    `ts_ms > 0` derives the day from the timestamp (always wins over any
    supplied date); `ts_ms == 0` has no timestamp so the caller-supplied date
    is used. Negative timestamps are rejected, mirroring the API schema `ge=0`.
    """
    if ts_ms < 0:
        raise ValueError("ts_ms must be >= 0")
    if ts_ms > 0:
        return datetime.fromtimestamp(ts_ms / 1000, UTC8).date().isoformat()
    if not fallback_date:
        raise ValueError("date is required when ts_ms is 0")
    return fallback_date


def _normalize_event(ev: Mapping[str, Any]) -> dict[str, Any]:
    ts_ms = int(ev["ts_ms"])
    if ts_ms < 0:
        raise ValueError("ts_ms must be >= 0")
    return {
        "event_key": ev["event_key"],
        "ts_ms": ts_ms,
        "date": event_bucket_date(ts_ms, ev.get("date")),
        "client": ev.get("client") or "",
        "model_id": ev["model_id"],
        "provider_id": ev.get("provider_id"),
        "session_id": ev.get("session_id"),
        "input_tokens": int(ev.get("input_tokens", 0)),
        "output_tokens": int(ev.get("output_tokens", 0)),
        "cache_read_tokens": int(ev.get("cache_read_tokens", 0)),
        "cache_write_tokens": int(ev.get("cache_write_tokens", 0)),
        "reasoning_tokens": int(ev.get("reasoning_tokens", 0)),
        "message_count": int(ev.get("message_count", 1)),
        "cost_usd": ev.get("cost_usd"),
    }


def _dedup_events(events: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Normalize incoming events; a duplicate event_key in one batch is last-wins."""
    out: dict[str, dict[str, Any]] = {}
    for ev in events:
        norm = _normalize_event(ev)
        out[norm["event_key"]] = norm
    return out


def _fetch_events_by_keys(
    conn: sqlite3.Connection, source_id: str, keys: Sequence[str]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(keys), _KEY_CHUNK):
        chunk = keys[i : i + _KEY_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        cur = conn.execute(
            f"SELECT {_EVENT_SELECT_COLS} FROM usage_event "
            f"WHERE source_id = ? AND event_key IN ({placeholders})",
            (source_id, *chunk),
        )
        for row in cur.fetchall():
            d = dict(zip(("event_key", *_EVENT_STATE_KEYS), row))
            out[d["event_key"]] = d
    return out


def _event_state(ev: Mapping[str, Any]) -> tuple:
    return tuple(ev[k] for k in _EVENT_STATE_KEYS)


def _dates_with_events(
    conn: sqlite3.Connection, source_id: str, dates: Sequence[str]
) -> set[str]:
    out: set[str] = set()
    for i in range(0, len(dates), _KEY_CHUNK):
        chunk = dates[i : i + _KEY_CHUNK]
        placeholders = ", ".join("?" for _ in chunk)
        out.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT date FROM usage_event "
                f"WHERE source_id = ? AND date IN ({placeholders})",
                (source_id, *chunk),
            )
        )
    return out


def _restore_archived_legacy_rows(
    conn: sqlite3.Connection, source_id: str, day: str
) -> int:
    """Restore one (source, date) legacy snapshot from archive to usage_point.

    Returns the number of restored model rows; removes that day's archive rows
    only when a snapshot was found.
    """
    archived = conn.execute(
        "SELECT model_id, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens, updated_at "
        "FROM usage_point_archive WHERE source_id = ? AND date = ?",
        (source_id, day),
    ).fetchall()
    if not archived:
        return 0
    for model_id, i, o, cr, cw, rs, upd in archived:
        conn.execute(
            "INSERT INTO usage_point "
            "(date, source_id, model_id, input_tokens, output_tokens, "
            " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
            " updated_at, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'legacy') "
            "ON CONFLICT(date, source_id, model_id) DO UPDATE SET "
            "input_tokens=excluded.input_tokens, "
            "output_tokens=excluded.output_tokens, "
            "cache_read_tokens=excluded.cache_read_tokens, "
            "cache_write_tokens=excluded.cache_write_tokens, "
            "reasoning_tokens=excluded.reasoning_tokens, "
            "updated_at=excluded.updated_at, "
            "origin='legacy'",
            (day, source_id, model_id, i, o, cr, cw, rs, upd),
        )
    conn.execute(
        "DELETE FROM usage_point_archive WHERE source_id = ? AND date = ?",
        (source_id, day),
    )
    return len(archived)


def _recompute_usage_point_day(
    conn: sqlite3.Connection, source_id: str, day: str, now: str
) -> None:
    """Rebuild one (source, date) slice of `usage_point` from `usage_event`.

    Legacy rows found on the day are snapshotted into `usage_point_archive`
    (INSERT OR IGNORE, so repeated event writes never overwrite the original
    legacy snapshot) before being replaced by the event aggregate.

    When no events remain on the day (e.g. an event_key was corrected to
    another date), event-derived rows are dropped and any archived legacy
    snapshot is restored to `usage_point` with `origin='legacy'` and removed
    from the archive — the same restoration semantics as `rollback_events`.
    Days with neither events nor an archive are simply cleared of event rows
    (no legacy rows are fabricated).
    """
    agg = conn.execute(
        "SELECT model_id, SUM(input_tokens), SUM(output_tokens), "
        "SUM(cache_read_tokens), SUM(cache_write_tokens), SUM(reasoning_tokens) "
        "FROM usage_event WHERE source_id = ? AND date = ? GROUP BY model_id",
        (source_id, day),
    ).fetchall()

    if not agg:
        conn.execute(
            "DELETE FROM usage_point WHERE date = ? AND source_id = ? AND origin = 'events'",
            (day, source_id),
        )
        _restore_archived_legacy_rows(conn, source_id, day)
        return

    legacy_rows = conn.execute(
        "SELECT model_id, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens, updated_at "
        "FROM usage_point WHERE date = ? AND source_id = ? AND origin = 'legacy'",
        (day, source_id),
    ).fetchall()
    if legacy_rows:
        for row in legacy_rows:
            conn.execute(
                "INSERT OR IGNORE INTO usage_point_archive "
                "(date, source_id, model_id, input_tokens, output_tokens, "
                " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
                " updated_at, archived_at, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (day, source_id, *row, now, "replaced_by_events"),
            )
        conn.execute(
            "DELETE FROM usage_point WHERE date = ? AND source_id = ?",
            (day, source_id),
        )
    else:
        conn.execute(
            "DELETE FROM usage_point WHERE date = ? AND source_id = ? AND origin = 'events'",
            (day, source_id),
        )

    for model_id, in_tok, out_tok, cr_tok, cw_tok, rs_tok in agg:
        conn.execute(
            "INSERT INTO usage_point "
            "(date, source_id, model_id, input_tokens, output_tokens, "
            " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
            " updated_at, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'events') "
            "ON CONFLICT(date, source_id, model_id) DO UPDATE SET "
            "input_tokens=excluded.input_tokens, "
            "output_tokens=excluded.output_tokens, "
            "cache_read_tokens=excluded.cache_read_tokens, "
            "cache_write_tokens=excluded.cache_write_tokens, "
            "reasoning_tokens=excluded.reasoning_tokens, "
            "updated_at=excluded.updated_at, "
            "origin='events'",
            (
                day,
                source_id,
                model_id,
                in_tok or 0,
                out_tok or 0,
                cr_tok or 0,
                cw_tok or 0,
                rs_tok or 0,
                now,
            ),
        )


def _event_row_totals_by_model(
    conn: sqlite3.Connection,
    source_id: str,
    day: str,
    *,
    exclude_keys: set[str] | None = None,
) -> dict[str, list[int]]:
    out: dict[str, list[int]] = {}
    cur = conn.execute(
        "SELECT event_key, model_id, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, reasoning_tokens "
        "FROM usage_event WHERE source_id = ? AND date = ?",
        (source_id, day),
    )
    for event_key, model_id, i, o, cr, cw, rs in cur.fetchall():
        if exclude_keys and event_key in exclude_keys:
            continue
        slot = out.setdefault(model_id, [0, 0, 0, 0, 0])
        slot[0] += i or 0
        slot[1] += o or 0
        slot[2] += cr or 0
        slot[3] += cw or 0
        slot[4] += rs or 0
    return out


def preview_events(
    conn: sqlite3.Connection,
    source_id: str,
    events: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compute the per-date diff an event batch would produce (no writes)."""
    events_list = list(events)
    dedup = _dedup_events(events_list)
    existing = _fetch_events_by_keys(conn, source_id, list(dedup))
    touched: set[str] = {ev["date"] for ev in dedup.values()}
    for key, ev in dedup.items():
        old = existing.get(key)
        if old is not None and old["date"] != ev["date"]:
            touched.add(old["date"])

    incoming_keys = set(dedup)
    dates_out: list[dict[str, Any]] = []
    sum_old = 0
    sum_new = 0
    dates_changed = 0
    for day in sorted(touched):
        old_models: dict[str, list[int]] = {}
        for model_id, i, o, cr, cw, rs in conn.execute(
            "SELECT model_id, SUM(input_tokens), SUM(output_tokens), "
            "SUM(cache_read_tokens), SUM(cache_write_tokens), SUM(reasoning_tokens) "
            "FROM usage_point WHERE source_id = ? AND date = ? GROUP BY model_id",
            (source_id, day),
        ).fetchall():
            old_models[model_id] = [i or 0, o or 0, cr or 0, cw or 0, rs or 0]

        new_models = _event_row_totals_by_model(
            conn, source_id, day, exclude_keys=incoming_keys
        )
        for ev in dedup.values():
            if ev["date"] != day:
                continue
            slot = new_models.setdefault(ev["model_id"], [0, 0, 0, 0, 0])
            slot[0] += ev["input_tokens"]
            slot[1] += ev["output_tokens"]
            slot[2] += ev["cache_read_tokens"]
            slot[3] += ev["cache_write_tokens"]
            slot[4] += ev["reasoning_tokens"]

        models_out: list[dict[str, Any]] = []
        day_old = 0
        day_new = 0
        any_changed = False
        for model_id in sorted(set(old_models) | set(new_models)):
            old_vals = old_models.get(model_id, [0, 0, 0, 0, 0])
            new_vals = new_models.get(model_id, [0, 0, 0, 0, 0])
            old_total = sum(old_vals)
            new_total = sum(new_vals)
            in_old = model_id in old_models
            in_new = model_id in new_models
            if not in_old and in_new:
                status = "new"
            elif in_old and not in_new:
                status = "removed"
            elif old_vals != new_vals:
                status = "changed"
            else:
                status = "unchanged"
            if status != "unchanged":
                any_changed = True
            day_old += old_total
            day_new += new_total
            models_out.append(
                {
                    "model_id": model_id,
                    "old_total": old_total,
                    "new_total": new_total,
                    "delta_total": new_total - old_total,
                    "status": status,
                }
            )
        if any_changed:
            dates_changed += 1
        sum_old += day_old
        sum_new += day_new
        dates_out.append(
            {
                "date": day,
                "old_total": day_old,
                "new_total": day_new,
                "delta_total": day_new - day_old,
                "models": models_out,
            }
        )

    return {
        "ok": True,
        "dry_run": True,
        "received": len(events_list),
        "dates": dates_out,
        "summary": {
            "dates": len(dates_out),
            "dates_changed": dates_changed,
            "old_total": sum_old,
            "new_total": sum_new,
            "delta_total": sum_new - sum_old,
        },
    }


@_write_txn
def upsert_events(
    conn: sqlite3.Connection,
    source_id: str,
    events: Iterable[Mapping[str, Any]],
    *,
    batch_id: str | None = None,
    agent_version: str | None = None,
    tokscale_version: str | None = None,
    agent_platform: str | None = None,
    last_ip: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Idempotently apply one per-message event batch in the caller's transaction.

    Bypasses `frozen_before` entirely (historical backfill is allowed). Re-sent
    event keys update in place; every touched UTC+8 day is then re-aggregated
    into `usage_point` with `origin='events'`. The caller commits.
    """
    ts = now or datetime.now(UTC8).isoformat()
    batch = (batch_id or "").strip() or uuid.uuid4().hex
    events_list = list(events)
    dedup = _dedup_events(events_list)
    existing = _fetch_events_by_keys(conn, source_id, list(dedup))

    clean_agent_version = (agent_version or "").strip()[:64] or None
    clean_tokscale_version = (tokscale_version or "").strip()[:64] or None
    clean_agent_platform = (agent_platform or "").strip()[:64] or None
    clean_ip = (last_ip or "").strip() or None

    inserted = updated = unchanged = 0
    touched: set[str] = set()
    for key, ev in dedup.items():
        day = ev["date"]
        touched.add(day)
        old = existing.get(key)
        if old is None:
            conn.execute(
                "INSERT INTO usage_event "
                "(source_id, event_key, ts_ms, date, client, model_id, "
                " provider_id, session_id, input_tokens, output_tokens, "
                " cache_read_tokens, cache_write_tokens, reasoning_tokens, "
                " message_count, cost_usd, agent_version, tokscale_version, "
                " agent_platform, batch_id, ingested_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    source_id,
                    key,
                    ev["ts_ms"],
                    day,
                    ev["client"],
                    ev["model_id"],
                    ev["provider_id"],
                    ev["session_id"],
                    ev["input_tokens"],
                    ev["output_tokens"],
                    ev["cache_read_tokens"],
                    ev["cache_write_tokens"],
                    ev["reasoning_tokens"],
                    ev["message_count"],
                    ev["cost_usd"],
                    clean_agent_version,
                    clean_tokscale_version,
                    clean_agent_platform,
                    batch,
                    ts,
                    ts,
                ),
            )
            inserted += 1
        else:
            if old["date"] != day:
                touched.add(old["date"])
            if _event_state(old) == _event_state(ev):
                unchanged += 1
            else:
                conn.execute(
                    "UPDATE usage_event SET "
                    "ts_ms=?, date=?, client=?, model_id=?, provider_id=?, "
                    "session_id=?, input_tokens=?, output_tokens=?, "
                    "cache_read_tokens=?, cache_write_tokens=?, "
                    "reasoning_tokens=?, message_count=?, cost_usd=?, "
                    "agent_version=COALESCE(?, agent_version), "
                    "tokscale_version=COALESCE(?, tokscale_version), "
                    "agent_platform=COALESCE(?, agent_platform), "
                    "batch_id=?, updated_at=? "
                    "WHERE source_id=? AND event_key=?",
                    (
                        ev["ts_ms"],
                        day,
                        ev["client"],
                        ev["model_id"],
                        ev["provider_id"],
                        ev["session_id"],
                        ev["input_tokens"],
                        ev["output_tokens"],
                        ev["cache_read_tokens"],
                        ev["cache_write_tokens"],
                        ev["reasoning_tokens"],
                        ev["message_count"],
                        ev["cost_usd"],
                        clean_agent_version,
                        clean_tokscale_version,
                        clean_agent_platform,
                        batch,
                        ts,
                        source_id,
                        key,
                    ),
                )
                updated += 1

    dates_sorted = sorted(touched)
    for day in dates_sorted:
        _recompute_usage_point_day(conn, source_id, day, ts)

    conn.execute(
        "INSERT OR REPLACE INTO usage_event_batch "
        "(batch_id, source_id, received_at, event_count, inserted, updated, "
        " unchanged, dates) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            batch,
            source_id,
            ts,
            len(events_list),
            inserted,
            updated,
            unchanged,
            json.dumps(dates_sorted),
        ),
    )

    # Touch the source row exactly like a legacy report, but never
    # frozen_before: events deliberately ignore the freeze watermark.
    conn.execute(
        "INSERT INTO source "
        "(source_id, last_seen, last_ip, agent_version, tokscale_version, agent_platform) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET "
        "last_seen=excluded.last_seen, "
        "last_ip=COALESCE(excluded.last_ip, source.last_ip), "
        "agent_version=COALESCE(excluded.agent_version, source.agent_version), "
        "tokscale_version=COALESCE(excluded.tokscale_version, source.tokscale_version), "
        "agent_platform=COALESCE(excluded.agent_platform, source.agent_platform), "
        "stale_dismissed_at=NULL, "
        "hidden_at=NULL",
        (
            source_id,
            ts,
            clean_ip,
            clean_agent_version,
            clean_tokscale_version,
            clean_agent_platform,
        ),
    )

    return {
        "ok": True,
        "dry_run": False,
        "batch_id": batch,
        "received": len(events_list),
        "inserted": inserted,
        "updated": updated,
        "unchanged": unchanged,
        "dates": dates_sorted,
    }


@_write_txn
def rollback_events(
    conn: sqlite3.Connection,
    source_id: str,
    dates: Sequence[str] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """Delete events (all dates when `dates` is None) and restore legacy state.

    For every affected day the event-derived `usage_point` rows are deleted and
    any archived legacy snapshot is restored with `origin='legacy'` and removed
    from `usage_point_archive`. Raises KeyError for an unknown source.
    """
    source_exists = conn.execute(
        "SELECT 1 FROM source WHERE source_id = ?", (source_id,)
    ).fetchone()
    has_events = conn.execute(
        "SELECT 1 FROM usage_event WHERE source_id = ? LIMIT 1", (source_id,)
    ).fetchone()
    if not source_exists and not has_events:
        raise KeyError(source_id)

    if dates is None:
        date_set: set[str] = set()
        date_set.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT date FROM usage_event WHERE source_id = ?",
                (source_id,),
            )
        )
        date_set.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT date FROM usage_point "
                "WHERE source_id = ? AND origin = 'events'",
                (source_id,),
            )
        )
        date_set.update(
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT date FROM usage_point_archive "
                "WHERE source_id = ?",
                (source_id,),
            )
        )
        target_dates = sorted(date_set)
    else:
        target_dates = sorted(set(dates))

    deleted_events = 0
    restored_points = 0
    deleted_event_points = 0
    for day in target_dates:
        cur = conn.execute(
            "DELETE FROM usage_event WHERE source_id = ? AND date = ?",
            (source_id, day),
        )
        deleted_events += cur.rowcount
        cur = conn.execute(
            "DELETE FROM usage_point "
            "WHERE source_id = ? AND date = ? AND origin = 'events'",
            (source_id, day),
        )
        deleted_event_points += cur.rowcount
        restored_points += _restore_archived_legacy_rows(conn, source_id, day)

    return {
        "ok": True,
        "deleted_events": deleted_events,
        "affected_dates": target_dates,
        "restored_points": restored_points,
        "deleted_event_points": deleted_event_points,
    }


# UTC+8 hour (0..23) of an event row. ts_ms == 0 has no clock time and lands
# in hour 0, matching query_hourly's bucket fallback. The store rejects
# negative ts_ms on write (`_normalize_event`, mirroring the API schema's
# `ge=0`), but this expression also maps NULL / non-positive values to hour 0
# so legacy or hand-edited rows stay consistent with query_event_list's
# rendering. Kept as a SQL expression so the hourly GROUP BY and the
# event-list hour filter share one definition and the filter applies before
# LIMIT/OFFSET (so the total count matches).
_EVENT_HOUR_SQL = (
    "CASE WHEN ts_ms IS NULL OR ts_ms <= 0 THEN 0 "
    "ELSE ((ts_ms / 1000 + 28800) % 86400) / 3600 END"
)


def query_hourly(
    conn: sqlite3.Connection,
    day: str,
    alias_lookup: Mapping[str, str],
    *,
    source_id: str | None = None,
    exclude_source_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """24 UTC+8 hour buckets for `day`, alias-resolved per (hour, label).

    Aggregation happens in SQL by (UTC+8 hour, model_id); aliases are merged
    afterwards in Python because the alias map lives in config, not the DB.
    """
    where = "date = ?"
    params: list[Any] = [day]
    if source_id:
        where += " AND source_id = ?"
        params.append(source_id)
    if exclude_source_ids:
        placeholders = ", ".join("?" for _ in exclude_source_ids)
        where += f" AND source_id NOT IN ({placeholders})"
        params.extend(exclude_source_ids)
    agg_rows = conn.execute(
        f"SELECT {_EVENT_HOUR_SQL} AS hour, model_id, COUNT(*), "
        "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
        "COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(cache_write_tokens), 0), "
        "COALESCE(SUM(reasoning_tokens), 0) "
        f"FROM usage_event WHERE {where} GROUP BY hour, model_id",
        params,
    ).fetchall()

    event_count = 0
    buckets: dict[tuple[int, str], dict[str, Any]] = {}
    for hour, model_id, count, i, o, cr, cw, rs in agg_rows:
        event_count += int(count or 0)
        label = alias_lookup.get(model_id, model_id)
        slot = buckets.setdefault(
            (hour, label),
            {
                "raw_ids": set(),
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "total": 0,
            },
        )
        i, o, cr, cw, rs = i or 0, o or 0, cr or 0, cw or 0, rs or 0
        slot["raw_ids"].add(model_id)
        slot["input_tokens"] += i
        slot["output_tokens"] += o
        slot["cache_read_tokens"] += cr
        slot["cache_write_tokens"] += cw
        slot["reasoning_tokens"] += rs
        slot["total"] += i + o + cr + cw + rs

    hours: list[dict[str, Any]] = [
        {"hour": h, "total": 0, "models": {}} for h in range(24)
    ]
    for (hour, label), slot in buckets.items():
        hours[hour]["total"] += slot["total"]
        hours[hour]["models"][label] = slot

    hours_out: list[dict[str, Any]] = []
    for h in hours:
        models = [
            {
                "label": label,
                "raw_ids": sorted(slot["raw_ids"]),
                "input_tokens": slot["input_tokens"],
                "output_tokens": slot["output_tokens"],
                "cache_read_tokens": slot["cache_read_tokens"],
                "cache_write_tokens": slot["cache_write_tokens"],
                "reasoning_tokens": slot["reasoning_tokens"],
                "total": slot["total"],
            }
            for label, slot in sorted(
                h["models"].items(), key=lambda kv: (-kv[1]["total"], kv[0])
            )
        ]
        hours_out.append({"hour": h["hour"], "total": h["total"], "models": models})

    return {
        "date": day,
        "has_events": event_count > 0,
        "event_count": event_count,
        "hours": hours_out,
    }


_EPOCH_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _utc8_date_from_ms(ts_ms: int) -> date:
    """Convert positive epoch milliseconds to a UTC+8 calendar date safely on all platforms."""
    return (_EPOCH_UTC + timedelta(milliseconds=ts_ms)).astimezone(UTC8).date()


def query_model_usage_in_window(
    conn: sqlite3.Connection,
    start_ms: int,
    end_ms: int,
    *,
    source_ids: Sequence[str] | None = None,
) -> list[tuple[str, int]]:
    """Aggregate 5-category token totals per raw `model_id` in `[start_ms, end_ms)`.

    Rows with `ts_ms == 0` carry no timestamp and are always excluded.
    Bounds `date BETWEEN` with a ±1 day UTC+8 safety margin so SQLite scans
    the covering index `idx_usage_event_date_hourly` without boundary misses.

    `source_ids`:
      - `None`: aggregate across all sources (consistent with the Usage tab).
      - empty sequence (`()` / `[]`): return `[]` cleanly without SQL.
      - non-empty sequence: restrict to `source_id IN (?, ...)`.

    Returns un-aliased `(raw_model_id, total_tokens)` pairs with
    `total_tokens > 0`, sorted by `(-total_tokens, raw_model_id)`.
    """
    if source_ids is not None:
        if isinstance(source_ids, (str, bytes)):
            raise TypeError("source_ids must be a sequence of source IDs, not a string")
        source_list = list(dict.fromkeys(source_ids))
        if not source_list:
            return []
    else:
        source_list = None

    effective_start_ms = max(int(start_ms), 1)
    end_ms_int = int(end_ms)
    if end_ms_int <= effective_start_ms:
        return []

    start_date = (_utc8_date_from_ms(effective_start_ms) - timedelta(days=1)).isoformat()
    end_date = (_utc8_date_from_ms(end_ms_int) + timedelta(days=1)).isoformat()

    clauses = [
        "date BETWEEN ? AND ?",
        "ts_ms >= ?",
        "ts_ms < ?",
    ]
    params: list[Any] = [start_date, end_date, effective_start_ms, end_ms_int]
    if source_list is not None:
        placeholders = ", ".join("?" for _ in source_list)
        clauses.append(f"source_id IN ({placeholders})")
        params.extend(source_list)

    where = " AND ".join(clauses)
    rows = conn.execute(
        "SELECT model_id, "
        "COALESCE(SUM(input_tokens), 0) + COALESCE(SUM(output_tokens), 0) "
        "+ COALESCE(SUM(cache_read_tokens), 0) + COALESCE(SUM(cache_write_tokens), 0) "
        "+ COALESCE(SUM(reasoning_tokens), 0) AS total "
        f"FROM usage_event WHERE {where} "
        "GROUP BY model_id HAVING total > 0 "
        "ORDER BY total DESC, model_id",
        params,
    ).fetchall()
    return [(model_id, int(total)) for model_id, total in rows]


def query_event_list(
    conn: sqlite3.Connection,
    day: str,
    alias_lookup: Mapping[str, str],
    *,
    source_id: str | None = None,
    model_id: str | None = None,
    exclude_source_ids: Sequence[str] = (),
    hour: int | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Raw per-message events for `day`, ordered by (ts_ms, event_key)."""
    limit = max(1, min(int(limit), 1000))
    offset = max(0, int(offset))
    clauses = ["date = ?"]
    params: list[Any] = [day]
    if source_id:
        clauses.append("source_id = ?")
        params.append(source_id)
    if model_id:
        clauses.append("model_id = ?")
        params.append(model_id)
    if exclude_source_ids:
        placeholders = ", ".join("?" for _ in exclude_source_ids)
        clauses.append(f"source_id NOT IN ({placeholders})")
        params.extend(exclude_source_ids)
    if hour is not None:
        clauses.append(f"{_EVENT_HOUR_SQL} = ?")
        params.append(int(hour))
    where = " AND ".join(clauses)
    total = conn.execute(
        f"SELECT COUNT(*) FROM usage_event WHERE {where}", params
    ).fetchone()[0]
    cur = conn.execute(
        "SELECT event_key, ts_ms, client, model_id, source_id, provider_id, "
        "session_id, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens, message_count, cost_usd "
        f"FROM usage_event WHERE {where} "
        "ORDER BY ts_ms, event_key LIMIT ? OFFSET ?",
        (*params, limit, offset),
    )
    day_date = date.fromisoformat(day)
    events: list[dict[str, Any]] = []
    for (
        event_key,
        ts_ms,
        client,
        raw_model_id,
        ev_source_id,
        provider_id,
        session_id,
        i,
        o,
        cr,
        cw,
        rs,
        message_count,
        cost_usd,
    ) in cur.fetchall():
        if ts_ms and ts_ms > 0:
            dt = datetime.fromtimestamp(ts_ms / 1000, UTC8)
        else:
            # ts_ms == 0 carries no clock time; render midnight (hour 0) of
            # the bucket day, matching the hourly endpoint's fallback.
            dt = datetime(day_date.year, day_date.month, day_date.day, tzinfo=UTC8)
        i, o, cr, cw, rs = i or 0, o or 0, cr or 0, cw or 0, rs or 0
        events.append(
            {
                "event_key": event_key,
                "ts_ms": ts_ms,
                "time": dt.isoformat(),
                "client": client,
                "model_id": raw_model_id,
                "label": alias_lookup.get(raw_model_id, raw_model_id),
                "source_id": ev_source_id,
                "provider_id": provider_id,
                "session_id": session_id,
                "input_tokens": i,
                "output_tokens": o,
                "cache_read_tokens": cr,
                "cache_write_tokens": cw,
                "reasoning_tokens": rs,
                "total": i + o + cr + cw + rs,
                "message_count": message_count,
                "cost_usd": cost_usd,
            }
        )
    return {
        "date": day,
        "total": int(total or 0),
        "limit": limit,
        "offset": offset,
        "events": events,
    }


@dataclass
class TimeseriesRow:
    """One aggregated (date, canonical label) row, post-aliasing."""
    date: str
    label: str
    raw_ids: list[str]
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    reasoning_tokens: int
    total: int
    # Per-raw-id token tuples (input, output, cache_read, cache_write,
    # reasoning) so callers can price each raw model at its own rate and sum
    # per canonical label — the alias display name itself has no price.
    raw_breakdown: dict[str, tuple[int, int, int, int, int]] = field(
        default_factory=dict
    )


_TIMESERIES_USAGE_CONDITION = """
date BETWEEN ? AND ?
AND (input_tokens > 0 OR output_tokens > 0 OR cache_read_tokens > 0
     OR cache_write_tokens > 0 OR reasoning_tokens > 0)
"""


def timeseries_date_bounds(days: int, end_date: date | None = None) -> tuple[date, date]:
    end_date = end_date or datetime.now(UTC8).date()
    return end_date - timedelta(days=days - 1), end_date


def query_timeseries(
    conn: sqlite3.Connection,
    days: int,
    alias_lookup: dict[str, str],
    *,
    exclude_source_ids: Sequence[str] = (),
    end_date: date | None = None,
) -> list[TimeseriesRow]:
    """Return alias-resolved, cross-source SUMmed rows for the last `days` days.

    Storage keeps raw model_ids; here each is mapped through `alias_lookup`
    (defaulting to the raw id itself), then re-aggregated by (date, label)
    so multiple raw ids sharing a canonical label collapse into one row.

    `total` is the sum of all five token categories (input + output +
    cache_read + cache_write + reasoning), matching tokscale's totalTokens.
    """
    start, end = timeseries_date_bounds(days, end_date)
    source_filter = ""
    if exclude_source_ids:
        placeholders = ", ".join("?" for _ in exclude_source_ids)
        source_filter = f"AND source_id NOT IN ({placeholders}) "
    cur = conn.execute(
        "SELECT date, model_id, "
        "SUM(input_tokens), SUM(output_tokens), "
        "SUM(cache_read_tokens), SUM(cache_write_tokens), SUM(reasoning_tokens) "
        f"FROM usage_point WHERE {_TIMESERIES_USAGE_CONDITION} "
        f"{source_filter}"
        "GROUP BY date, model_id ORDER BY date, model_id",
        (start.isoformat(), end.isoformat(), *exclude_source_ids),
    )
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for d, model_id, in_tok, out_tok, cr_tok, cw_tok, rs_tok in cur.fetchall():
        label = alias_lookup.get(model_id, model_id)
        in_tok = in_tok or 0
        out_tok = out_tok or 0
        cr_tok = cr_tok or 0
        cw_tok = cw_tok or 0
        rs_tok = rs_tok or 0
        slot = agg.setdefault(
            (d, label),
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "reasoning_tokens": 0,
                "total": 0,
                "raw_ids": set(),
                "raw_breakdown": {},
            },
        )
        slot["input_tokens"] += in_tok
        slot["output_tokens"] += out_tok
        slot["cache_read_tokens"] += cr_tok
        slot["cache_write_tokens"] += cw_tok
        slot["reasoning_tokens"] += rs_tok
        slot["total"] += in_tok + out_tok + cr_tok + cw_tok + rs_tok
        slot["raw_ids"].add(model_id)
        prev = slot["raw_breakdown"].get(model_id, (0, 0, 0, 0, 0))
        slot["raw_breakdown"][model_id] = (
            prev[0] + in_tok,
            prev[1] + out_tok,
            prev[2] + cr_tok,
            prev[3] + cw_tok,
            prev[4] + rs_tok,
        )

    rows = []
    for (d, label), v in sorted(agg.items()):
        rows.append(
            TimeseriesRow(
                date=d,
                label=label,
                raw_ids=sorted(v["raw_ids"]),
                input_tokens=v["input_tokens"],
                output_tokens=v["output_tokens"],
                cache_read_tokens=v["cache_read_tokens"],
                cache_write_tokens=v["cache_write_tokens"],
                reasoning_tokens=v["reasoning_tokens"],
                total=v["total"],
                raw_breakdown=dict(v["raw_breakdown"]),
            )
        )
    return rows


def list_timeseries_sources(
    conn: sqlite3.Connection,
    days: int,
    *,
    end_date: date | None = None,
) -> list[tuple[str, str | None]]:
    """List devices with usage in the selected date range, including excluded devices."""
    start, end = timeseries_date_bounds(days, end_date)
    return conn.execute(
        "WITH devices AS ("
        f"    SELECT DISTINCT source_id FROM usage_point WHERE {_TIMESERIES_USAGE_CONDITION}"
        ") "
        "SELECT devices.source_id, source.label FROM devices "
        "LEFT JOIN source USING (source_id) ORDER BY devices.source_id",
        (start.isoformat(), end.isoformat()),
    ).fetchall()


def count_events_by_date(
    conn: sqlite3.Connection,
    days: int,
    *,
    exclude_source_ids: Sequence[str] = (),
    end_date: date | None = None,
) -> dict[str, int]:
    """Per-day `usage_event` row counts for the same window as query_timeseries.

    Applies the same `exclude_source_ids` filter so a day's `has_events` /
    `event_count` reflects only the sources currently included in the chart.
    """
    start, end = timeseries_date_bounds(days, end_date)
    source_filter = ""
    params: list[Any] = [start.isoformat(), end.isoformat()]
    if exclude_source_ids:
        placeholders = ", ".join("?" for _ in exclude_source_ids)
        source_filter = f"AND source_id NOT IN ({placeholders})"
        params.extend(exclude_source_ids)
    rows = conn.execute(
        "SELECT date, COUNT(*) FROM usage_event "
        f"WHERE date BETWEEN ? AND ? {source_filter} GROUP BY date",
        params,
    ).fetchall()
    return {d: int(n or 0) for d, n in rows}


def list_raw_model_usage(conn: sqlite3.Connection, days: int) -> list[tuple[str, int]]:
    """(raw model_id, total tokens) for the last `days` days, busiest first.

    Deliberately un-aliased: pricing is per raw model id, so the admin price
    panel must list raw ids, not canonical display labels. `date` is
    "YYYY-MM-DD" text, which compares correctly as a string.
    """
    start = datetime.now(UTC8).date() - timedelta(days=days - 1)
    return [
        (model_id, int(total))
        for model_id, total in conn.execute(
            "SELECT model_id, "
            "SUM(input_tokens + output_tokens + cache_read_tokens "
            "    + cache_write_tokens + reasoning_tokens) AS total "
            "FROM usage_point WHERE date >= ? "
            "GROUP BY model_id HAVING total > 0 "
            "ORDER BY total DESC, model_id",
            (start.isoformat(),),
        )
    ]


def update_source_auth(
    conn: sqlite3.Connection, source_id: str, is_valid: bool, now: str
) -> None:
    """Record the latest push-auth outcome for a source.

    Only `auth_valid` and `last_auth_at` are touched; the row must already
    exist from `upsert_points` (which writes the source row on every report).
    """
    conn.execute(
        "UPDATE source SET auth_valid = ?, last_auth_at = ? WHERE source_id = ?",
        (1 if is_valid else 0, now, source_id),
    )


STALE_THRESHOLD = timedelta(hours=24)


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC8)
    return dt


def get_stale_sources(
    conn: sqlite3.Connection, now: datetime | None = None
) -> list[dict]:
    """Return reporting devices silent for more than 24h, minus dismissed ones.

    Only sources that have actually reported count (`last_seen NOT NULL`);
    push-card stub rows never alert. A zero-point report still bumps
    `last_seen`, so this tracks agent liveness, not usage volume. Rows whose
    `last_seen` cannot be parsed are skipped.
    """
    ref = now or datetime.now(UTC8)
    rows = conn.execute(
        "SELECT source_id, label, last_seen FROM source "
        "WHERE last_seen IS NOT NULL AND stale_dismissed_at IS NULL AND hidden_at IS NULL "
        "ORDER BY source_id"
    ).fetchall()
    out: list[dict] = []
    for source_id, label, last_seen in rows:
        seen_at = _parse_iso_dt(last_seen)
        if seen_at is None:
            continue
        if ref - seen_at > STALE_THRESHOLD:
            out.append(
                {"source_id": source_id, "label": label, "last_seen": last_seen}
            )
    return out


def set_source_label(
    conn: sqlite3.Connection, source_id: str, label: str | None
) -> bool:
    """Set a reporting machine's display name in the caller's transaction."""
    cur = conn.execute(
        "UPDATE source SET label = ? WHERE source_id = ? AND last_seen IS NOT NULL",
        ((label or "").strip() or None, source_id),
    )
    return cur.rowcount > 0


def dismiss_stale_source(
    conn: sqlite3.Connection, source_id: str, now: str
) -> bool:
    """Mark one source's stale alert as dismissed; caller must commit.

    Returns False when the source does not exist (for the endpoint's 404).
    The flag is cleared automatically by the next `upsert_points` report.
    """
    cur = conn.execute(
        "UPDATE source SET stale_dismissed_at = ? WHERE source_id = ?",
        (now, source_id),
    )
    return cur.rowcount > 0


def restore_stale_source(conn: sqlite3.Connection, source_id: str) -> bool:
    """Re-arm a previously dismissed stale alert; caller must commit.

    Returns False when the source does not exist (for the endpoint's 404).
    """
    cur = conn.execute(
        "UPDATE source SET stale_dismissed_at = NULL WHERE source_id = ?",
        (source_id,),
    )
    return cur.rowcount > 0


def hide_source(conn: sqlite3.Connection, source_id: str, now: str) -> bool:
    """Mark one usage-reporting source as hidden; caller must commit.

    Returns False when the source does not exist (for the endpoint's 404).
    Hidden sources keep all historical `usage_point` data intact, are excluded
    from stale alerts, and auto-unhide on the next `upsert_points` report.
    """
    cur = conn.execute(
        "UPDATE source SET hidden_at = ? WHERE source_id = ?",
        (now, source_id),
    )
    return cur.rowcount > 0


def unhide_source(conn: sqlite3.Connection, source_id: str) -> bool:
    """Restore a previously hidden usage-reporting source; caller must commit.

    Returns False when the source does not exist (for the endpoint's 404).
    """
    cur = conn.execute(
        "UPDATE source SET hidden_at = NULL WHERE source_id = ?",
        (source_id,),
    )
    return cur.rowcount > 0


def list_usage_sources(
    conn: sqlite3.Connection,
    alias_lookup: Mapping[str, str] | None = None,
    now: datetime | None = None,
    top_models_limit: int = 5,
) -> list[dict]:
    """Return reporting machines (`source.last_seen IS NOT NULL`) with usage stats.

    Push-card stub rows (`last_seen IS NULL`) are excluded because they are
    already managed under provider instances. Ordered by `last_seen` descending
    (most recently active first), tie-broken by `source_id`.
    """
    ref = now or datetime.now(UTC8)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC8)
    today = ref.astimezone(UTC8).date()
    today_str = today.isoformat()
    start_7d = (today - timedelta(days=6)).isoformat()
    start_30d = (today - timedelta(days=29)).isoformat()

    source_rows = conn.execute(
        "SELECT source_id, label, last_seen, frozen_before, auth_valid, "
        "       last_auth_at, stale_dismissed_at, hidden_at, last_ip, "
        "       agent_version, tokscale_version, agent_platform "
        "FROM source "
        "WHERE last_seen IS NOT NULL "
        "ORDER BY source_id"
    ).fetchall()
    if not source_rows:
        return []

    stats_by_source: dict[str, dict[str, Any]] = {}
    for (
        source_id,
        first_date,
        last_date,
        active_days,
        model_count,
        total_tokens,
        tokens_30d,
        tokens_7d,
        tokens_today,
    ) in conn.execute(
        "SELECT source_id, "
        "       MIN(date), "
        "       MAX(date), "
        "       COUNT(DISTINCT date), "
        "       COUNT(DISTINCT model_id), "
        "       SUM(input_tokens + output_tokens + cache_read_tokens "
        "           + cache_write_tokens + reasoning_tokens), "
        "       SUM(CASE WHEN date >= ? THEN input_tokens + output_tokens "
        "           + cache_read_tokens + cache_write_tokens + reasoning_tokens ELSE 0 END), "
        "       SUM(CASE WHEN date >= ? THEN input_tokens + output_tokens "
        "           + cache_read_tokens + cache_write_tokens + reasoning_tokens ELSE 0 END), "
        "       SUM(CASE WHEN date = ? THEN input_tokens + output_tokens "
        "           + cache_read_tokens + cache_write_tokens + reasoning_tokens ELSE 0 END) "
        "FROM usage_point "
        "GROUP BY source_id",
        (start_30d, start_7d, today_str),
    ):
        stats_by_source[source_id] = {
            "first_date": first_date,
            "last_date": last_date,
            "active_days": int(active_days or 0),
            "model_count": int(model_count or 0),
            "total_tokens": int(total_tokens or 0),
            "tokens_30d": int(tokens_30d or 0),
            "tokens_7d": int(tokens_7d or 0),
            "tokens_today": int(tokens_today or 0),
        }

    aliases = alias_lookup or {}
    models_by_source: dict[str, dict[str, int]] = {}
    for source_id, model_id, total in conn.execute(
        "SELECT source_id, model_id, "
        "       SUM(input_tokens + output_tokens + cache_read_tokens "
        "           + cache_write_tokens + reasoning_tokens) AS total "
        "FROM usage_point "
        "GROUP BY source_id, model_id "
        "HAVING total > 0"
    ):
        canonical = aliases.get(model_id, model_id)
        bucket = models_by_source.setdefault(source_id, {})
        bucket[canonical] = bucket.get(canonical, 0) + int(total or 0)

    enriched: list[tuple[tuple[int, float, str], dict[str, Any]]] = []
    for (
        source_id,
        label,
        last_seen,
        frozen_before,
        auth_valid,
        last_auth_at,
        stale_dismissed_at,
        hidden_at,
        last_ip,
        agent_version,
        tokscale_version,
        agent_platform,
    ) in source_rows:
        seen_at = _parse_iso_dt(last_seen)
        is_stale = (seen_at is not None) and ((ref - seen_at) > STALE_THRESHOLD)
        stats = stats_by_source.get(source_id, {})
        model_totals = models_by_source.get(source_id, {})
        top_models = [
            {"label": name, "tokens": tok}
            for name, tok in sorted(
                model_totals.items(), key=lambda kv: (-kv[1], kv[0])
            )[:top_models_limit]
        ]
        item = {
            "source_id": source_id,
            "label": label,
            "last_seen": last_seen,
            "is_stale": is_stale,
            "stale_dismissed": stale_dismissed_at is not None,
            "stale_dismissed_at": stale_dismissed_at,
            "hidden": hidden_at is not None,
            "hidden_at": hidden_at,
            "auth_valid": bool(auth_valid),
            "last_auth_at": last_auth_at,
            "frozen_before": frozen_before,
            "last_ip": last_ip,
            "agent_version": agent_version,
            "tokscale_version": tokscale_version,
            "agent_platform": agent_platform,
            "first_date": stats.get("first_date"),
            "last_date": stats.get("last_date"),
            "active_days": stats.get("active_days", 0),
            "model_count": stats.get("model_count", 0),
            "tokens_today": stats.get("tokens_today", 0),
            "tokens_7d": stats.get("tokens_7d", 0),
            "tokens_30d": stats.get("tokens_30d", 0),
            "total_tokens": stats.get("total_tokens", 0),
            "top_models": top_models,
        }
        sort_key = (0, -seen_at.timestamp(), source_id) if seen_at is not None else (1, 0.0, source_id)
        enriched.append((sort_key, item))

    enriched.sort(key=lambda pair: pair[0])
    return [item for _, item in enriched]


def _event_coverage_days(
    conn: sqlite3.Connection, source_id: str
) -> list[dict[str, Any]]:
    point_by_date: dict[str, dict[str, int]] = {}
    for (
        day,
        legacy_rows,
        event_rows,
        input_tokens,
        output_tokens,
        cache_read_tokens,
        cache_write_tokens,
        reasoning_tokens,
    ) in conn.execute(
        "SELECT date, "
        "SUM(CASE WHEN origin = 'legacy' THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN origin = 'events' THEN 1 ELSE 0 END), "
        "SUM(input_tokens), SUM(output_tokens), "
        "SUM(cache_read_tokens), SUM(cache_write_tokens), SUM(reasoning_tokens) "
        "FROM usage_point WHERE source_id = ? GROUP BY date",
        (source_id,),
    ).fetchall():
        point_by_date[day] = {
            "legacy_rows": int(legacy_rows or 0),
            "event_rows": int(event_rows or 0),
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "cache_read_tokens": int(cache_read_tokens or 0),
            "cache_write_tokens": int(cache_write_tokens or 0),
            "reasoning_tokens": int(reasoning_tokens or 0),
        }
    event_counts = {
        day: int(count or 0)
        for day, count in conn.execute(
            "SELECT date, COUNT(*) FROM usage_event WHERE source_id = ? GROUP BY date",
            (source_id,),
        ).fetchall()
    }
    archive_counts = {
        day: int(count or 0)
        for day, count in conn.execute(
            "SELECT date, COUNT(*) FROM usage_point_archive "
            "WHERE source_id = ? GROUP BY date",
            (source_id,),
        ).fetchall()
    }

    all_dates = sorted(set(point_by_date) | set(event_counts) | set(archive_counts))
    days_out: list[dict[str, Any]] = []
    for day in all_dates:
        p = point_by_date.get(day, {})
        ev_count = event_counts.get(day, 0)
        arch_count = archive_counts.get(day, 0)
        has_legacy = p.get("legacy_rows", 0) > 0 or arch_count > 0
        has_events = ev_count > 0 or p.get("event_rows", 0) > 0
        if has_legacy and has_events:
            origin = "mixed"
        elif has_events:
            origin = "events"
        else:
            origin = "legacy"
        i = p.get("input_tokens", 0)
        o = p.get("output_tokens", 0)
        cr = p.get("cache_read_tokens", 0)
        cw = p.get("cache_write_tokens", 0)
        rs = p.get("reasoning_tokens", 0)
        days_out.append(
            {
                "date": day,
                "origin": origin,
                "event_count": ev_count,
                "archived_rows": arch_count,
                "input_tokens": i,
                "output_tokens": o,
                "cache_read_tokens": cr,
                "cache_write_tokens": cw,
                "reasoning_tokens": rs,
                "total_tokens": i + o + cr + cw + rs,
            }
        )
    return days_out


def get_event_coverage(
    conn: sqlite3.Connection, source_id: str | None = None
) -> dict[str, Any]:
    """Summarize legacy-vs-event coverage per source, with optional daily detail.

    `legacy_days` counts dates currently backed by legacy `usage_point` rows
    (`origin='legacy'`); `events_days`, `total_events`, and the first/last
    event dates come from `usage_event`; `archived_rows` / `archived_days`
    report legacy snapshots retained in `usage_point_archive` after event
    replacement. Passing `source_id` narrows `sources` to that machine and
    populates `days[]` for it (`origin` is `legacy`, `events`, or `mixed` when
    a day has both legacy history — live or archived — and events). Raises
    KeyError for an unknown explicit `source_id`.
    """
    meta: dict[str, dict[str, Any]] = {}
    for sid, label, frozen_before in conn.execute(
        "SELECT source_id, label, frozen_before FROM source"
    ).fetchall():
        meta[sid] = {"label": label, "frozen_before": frozen_before}

    point_sources = {
        r[0] for r in conn.execute("SELECT DISTINCT source_id FROM usage_point")
    }
    legacy_days = {
        sid: int(n or 0)
        for sid, n in conn.execute(
            "SELECT source_id, COUNT(DISTINCT date) FROM usage_point "
            "WHERE origin = 'legacy' GROUP BY source_id"
        ).fetchall()
    }
    event_stats: dict[str, dict[str, Any]] = {}
    for sid, days, total, first_date, last_date in conn.execute(
        "SELECT source_id, COUNT(DISTINCT date), COUNT(*), MIN(date), MAX(date) "
        "FROM usage_event GROUP BY source_id"
    ).fetchall():
        event_stats[sid] = {
            "days": int(days or 0),
            "total": int(total or 0),
            "first": first_date,
            "last": last_date,
        }
    archive_stats: dict[str, dict[str, int]] = {}
    for sid, rows, days in conn.execute(
        "SELECT source_id, COUNT(*), COUNT(DISTINCT date) "
        "FROM usage_point_archive GROUP BY source_id"
    ).fetchall():
        archive_stats[sid] = {"rows": int(rows or 0), "days": int(days or 0)}
    batch_stats: dict[str, dict[str, Any]] = {}
    for sid, count, last_at in conn.execute(
        "SELECT source_id, COUNT(*), MAX(received_at) "
        "FROM usage_event_batch GROUP BY source_id"
    ).fetchall():
        batch_stats[sid] = {"count": int(count or 0), "last_at": last_at}
    last_batch_id: dict[str, str] = {}
    for sid, bid in conn.execute(
        "SELECT source_id, batch_id FROM usage_event_batch "
        "ORDER BY source_id, received_at, rowid"
    ).fetchall():
        last_batch_id[sid] = bid

    known = (
        {
            r[0]
            for r in conn.execute(
                "SELECT source_id FROM source WHERE last_seen IS NOT NULL"
            ).fetchall()
        }
        | point_sources
        | set(event_stats)
        | set(archive_stats)
        | set(batch_stats)
    )
    if source_id is not None and source_id not in known:
        raise KeyError(source_id)

    def summarize(sid: str) -> dict[str, Any]:
        ev = event_stats.get(sid, {})
        ar = archive_stats.get(sid, {})
        bc = batch_stats.get(sid, {})
        m = meta.get(sid, {})
        return {
            "source_id": sid,
            "label": m.get("label"),
            "legacy_days": legacy_days.get(sid, 0),
            "events_days": ev.get("days", 0),
            "total_events": ev.get("total", 0),
            "first_event_date": ev.get("first"),
            "last_event_date": ev.get("last"),
            "archived_rows": ar.get("rows", 0),
            "archived_days": ar.get("days", 0),
            "frozen_before": m.get("frozen_before"),
            "batch_count": bc.get("count", 0),
            "last_batch_at": bc.get("last_at"),
            "last_batch_id": last_batch_id.get(sid),
        }

    if source_id is None:
        return {
            "sources": [summarize(sid) for sid in sorted(known)],
            "source_id": None,
            "days": [],
        }

    return {
        "sources": [summarize(source_id)],
        "source_id": source_id,
        "days": _event_coverage_days(conn, source_id),
    }


def get_source_auth_status(conn: sqlite3.Connection) -> list[dict]:
    """Return authentication states for sources that have sent data."""
    rows = conn.execute(
        "SELECT source_id, label, last_seen, auth_valid, last_auth_at "
        "FROM source WHERE last_seen IS NOT NULL OR last_auth_at IS NOT NULL "
        "ORDER BY source_id"
    ).fetchall()
    return [
        {
            "source_id": source_id,
            "label": label,
            "last_seen": last_seen,
            "auth_valid": bool(auth_valid),
            "last_auth_at": last_auth_at,
        }
        for source_id, label, last_seen, auth_valid, last_auth_at in rows
    ]

