# Hide Usage Reporting Source Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a hide/unhide feature for retired usage-reporting machines in the admin page without affecting historical token usage data, excluding hidden machines from default lists, summary/badge counts, and homepage stale alerts, while automatically unhiding if a hidden machine reports again.

**Architecture:** Store hide state on the existing SQLite `source` table via an in-place migrated `hidden_at TEXT` column (mirroring `stale_dismissed_at`), reset it inside `upsert_points`, exclude hidden sources in `get_stale_sources`, expose `POST /api/admin/usage-sources/{source_id}/hide` and `/unhide` endpoints, and add a conditional `使用中 / 已隐藏` segmented filter with undo feedback to `#usage-sources-panel` in `admin.html`.

**Tech Stack:** Python 3.12+, SQLite (`sqlite3`), FastAPI, vanilla HTML/CSS/JS, `pytest`

**Spec:** `docs/superpowers/specs/2026-12-09-hide-usage-source-design.md`

## Global Constraints

- Never delete, modify, or filter `usage_point` rows when a source is hidden; `query_timeseries` and `list_raw_model_usage` remain untouched.
- In-place SQLite schema migration via `PRAGMA table_info(source)` + `ALTER TABLE source ADD COLUMN hidden_at TEXT`; no manual migration steps.
- Hidden status is excluded from config export/import (runtime `source` table state, matching `stale_dismissed_at`).
- When zero devices are hidden, `#usage-sources-toolbar` must stay hidden so the admin panel shows zero extra chrome.
- Keep backward compatibility on `GET /api/admin/usage-sources`: return all `last_seen IS NOT NULL` sources, enriched with `hidden: bool` and `hidden_at: str | None`.

## Review Focus

1. **Legacy DB upgrade without `hidden_at`**: opening an existing DB whose `source` table lacks `hidden_at` must add the column cleanly via `init_schema` and default existing rows to `hidden=False, hidden_at=None`.
2. **Historical usage invariance**: hiding a source with historical `usage_point` records must leave `query_timeseries` and `list_raw_model_usage` outputs byte-for-byte identical.
3. **Stale alert interaction**: hiding a stale source suppresses `get_stale_sources` / `GET /api/sources/stale`; unhiding a still-stale (not dismissed) source re-surfaces it; unknown `source_id` returns `False` / HTTP 404.
4. **Auto-unhide on report**: a subsequent `upsert_points` (even with `points=[]`) for a hidden source clears `hidden_at` to `NULL`, returning `hidden=False` and re-arming future stale alerts.
5. **Admin UI edge states**: when all sources are hidden, `使用中` shows a guidance message pointing to `已隐藏` instead of "还没有收到任何机器的用量上报"; when the last hidden source is unhidden (or auto-unhides on refresh), the filter resets to `active` and hides the toolbar; summary and sidebar nav badge exclude hidden sources from online/stale/auth-failed/outdated counts while showing `· N 台已隐藏` in the summary text.

---

## File Structure

- `ai_plan_insight/usage_store.py`: Add `hidden_at TEXT` schema & migration, clear `hidden_at=NULL` in `upsert_points`, filter `hidden_at IS NULL` in `get_stale_sources`, add `hide_source` / `unhide_source`, include `hidden` / `hidden_at` in `list_usage_sources`.
- `ai_plan_insight/admin_api.py`: Add `POST /api/admin/usage-sources/{source_id}/hide` and `POST /api/admin/usage-sources/{source_id}/unhide` under `protected`.
- `ai_plan_insight/admin.html`: Add conditional `#usage-sources-toolbar` (`使用中` / `已隐藏`), inline status/undo bar `#usage-sources-notice`, hide/unhide buttons and handlers, `row-hidden` styling & detail drawer status item, and hidden-aware `updateUsageSourcesSummary`.
- `tests/test_usage_store.py`, `tests/test_stale_sources.py`, `tests/test_admin_api.py`, `tests/test_admin_page.py`: Unit, integration, and HTML structure/JS behavior tests.

---

### Task 1: Store layer (`usage_store.py`) and stale-source filtering

**Files:**
- Modify: `ai_plan_insight/usage_store.py:35-89, 185-212, 366-420, 441-559`
- Test: `tests/test_usage_store.py`
- Test: `tests/test_stale_sources.py`

**Interfaces:**
- Consumes: existing `source` and `usage_point` tables in `usage_store.py`
- Produces:
  - `usage_store.hide_source(conn: sqlite3.Connection, source_id: str, now: str) -> bool`
  - `usage_store.unhide_source(conn: sqlite3.Connection, source_id: str) -> bool`
  - `usage_store.list_usage_sources(...)` items include `"hidden": bool` and `"hidden_at": str | None`
  - `usage_store.get_stale_sources(...)` excludes rows with `hidden_at IS NOT NULL`
  - `usage_store.upsert_points(...)` resets `hidden_at = NULL`

- [ ] **Step 1: Write failing tests in `tests/test_usage_store.py` and `tests/test_stale_sources.py`**

In `tests/test_usage_store.py`, add tests covering:
- `test_init_schema_adds_hidden_at_column_on_legacy_db(tmp_path)`: create `source` without `hidden_at`, insert a row with `last_seen`, call `init_schema(conn)`, verify `hidden_at` exists and `list_usage_sources` returns `hidden=False, hidden_at=None`.
- `test_hide_unhide_source_preserves_usage_and_resets_on_report(tmp_path)`: upsert points for `dev-a`, capture `query_timeseries` and `list_raw_model_usage` before hiding; call `hide_source(conn, "dev-a", ts)` -> `True`; verify `list_usage_sources` shows `hidden=True, hidden_at=ts`, while `query_timeseries` and `list_raw_model_usage` are unchanged; verify `hide_source(conn, "ghost", ts)` and `unhide_source(conn, "ghost")` return `False`; verify `unhide_source(conn, "dev-a")` -> `True` clears `hidden=False, hidden_at=None`; hide again, then call `upsert_points(conn, "dev-a", None, [], now=...)` and verify `hidden=False, hidden_at=None`.

In `tests/test_stale_sources.py`, add tests covering:
- `test_hidden_source_excluded_from_stale_alerts_until_unhidden_or_reported(tmp_path)`: stale `dev-a` (>24h) appears in `get_stale_sources`; after `hide_source`, `get_stale_sources` returns `[]`; after `unhide_source`, `dev-a` reappears; hide again, then `_report(conn, "dev-a", NOW - timedelta(days=2))` auto-unhides and makes `dev-a` reappear in `get_stale_sources`.
- `test_hidden_source_excluded_from_stale_endpoint(tmp_path, monkeypatch)`: stale `dev-a` hidden via `hide_source` is omitted from `GET /api/sources/stale`.

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `.venv\Scripts\pytest.exe tests/test_usage_store.py tests/test_stale_sources.py -q`
Expected: FAIL (`AttributeError: module 'ai_plan_insight.usage_store' has no attribute 'hide_source'`)

- [ ] **Step 3: Implement `hidden_at` support in `ai_plan_insight/usage_store.py`**

1. Add `hidden_at TEXT` to `_CREATE_SOURCE`, and in `init_schema` add:
   `if "hidden_at" not in cols: conn.execute("ALTER TABLE source ADD COLUMN hidden_at TEXT")`
   (update docstring accordingly).
2. In `upsert_points`, append `, hidden_at=NULL` to the `ON CONFLICT(source_id) DO UPDATE SET` clause.
3. In `get_stale_sources`, update `WHERE` to:
   `WHERE last_seen IS NOT NULL AND stale_dismissed_at IS NULL AND hidden_at IS NULL`.
4. Add `hide_source(conn: sqlite3.Connection, source_id: str, now: str) -> bool` and `unhide_source(conn: sqlite3.Connection, source_id: str) -> bool` directly after `restore_stale_source`.
5. In `list_usage_sources`, select `hidden_at` from `source` and include `"hidden": hidden_at is not None` and `"hidden_at": hidden_at` in each item dict.

- [ ] **Step 4: Run targeted tests to verify they pass**

Run: `.venv\Scripts\pytest.exe tests/test_usage_store.py tests/test_stale_sources.py -q`
Expected: PASS (0 failures)

- [ ] **Step 5: Commit**

```bash
git add ai_plan_insight/usage_store.py tests/test_usage_store.py tests/test_stale_sources.py
git commit -m "feat(store): support hiding usage sources with auto-unhide on report"
```

---

### Task 2: Admin API endpoints (`admin_api.py`)

**Files:**
- Modify: `ai_plan_insight/admin_api.py:355-386`
- Test: `tests/test_admin_api.py:123-144, 411-452`

**Interfaces:**
- Consumes: `usage_store.hide_source`, `usage_store.unhide_source`, `usage_store.list_usage_sources`
- Produces:
  - `POST /api/admin/usage-sources/{source_id}/hide` -> `200 {"ok": true}` | `401` | `404`
  - `POST /api/admin/usage-sources/{source_id}/unhide` -> `200 {"ok": true}` | `401` | `404`
  - `GET /api/admin/usage-sources` items include `hidden: bool`, `hidden_at: str | None`

- [ ] **Step 1: Write failing tests in `tests/test_admin_api.py`**

1. Add `("post", "/api/admin/usage-sources/m1/hide")` and `("post", "/api/admin/usage-sources/m1/unhide")` to `TestAuthGate.test_requires_login`.
2. In `TestUsageSources`:
   - `test_hide_and_unhide_endpoints(self, admin, db)`: seed a stale source `dev-old` with usage points, verify initial `hidden=False, hidden_at=None` and presence in `/api/sources/stale`; `POST /api/admin/usage-sources/dev-old/hide` returns 200 `{"ok": True}`, `/api/admin/usage-sources` reports `hidden=True` and non-null `hidden_at`, `/api/sources/stale` returns `[]`, and `/api/usage?days=30` still contains the device's usage; `POST /api/admin/usage-sources/dev-old/unhide` returns 200 `{"ok": True}`, restores `hidden=False, hidden_at=None`, and re-surfaces `dev-old` in `/api/sources/stale`.
   - `test_hide_and_unhide_unknown_source_return_404(self, admin)`: both endpoints return 404 for `ghost`.
   - `test_report_auto_unhides_hidden_source(self, admin, db)`: hide `dev-back`, then `POST /api/usage/report` for `dev-back`, verify `/api/admin/usage-sources` shows `hidden=False, hidden_at=None`.

- [ ] **Step 2: Run targeted tests to verify they fail**

Run: `.venv\Scripts\pytest.exe tests/test_admin_api.py -k "requires_login or UsageSources" -q`
Expected: FAIL (404 on `/hide` and `/unhide`)

- [ ] **Step 3: Implement `/hide` and `/unhide` endpoints in `ai_plan_insight/admin_api.py`**

Add `@protected.post("/usage-sources/{source_id}/hide")` and `@protected.post("/usage-sources/{source_id}/unhide")` right after `restore_usage_source_stale`, mirroring its error logging, commit, and 404 detail (`f"上报来源 {source_id} 不存在"`).

- [ ] **Step 4: Run targeted tests to verify they pass**

Run: `.venv\Scripts\pytest.exe tests/test_admin_api.py -q`
Expected: PASS (0 failures)

- [ ] **Step 5: Commit**

```bash
git add ai_plan_insight/admin_api.py tests/test_admin_api.py
git commit -m "feat(api): add admin hide and unhide endpoints for usage sources"
```

---

### Task 3: Admin UI conditional filter, actions, summary & undo notice (`admin.html`)

**Files:**
- Modify: `ai_plan_insight/admin.html` (`#usage-sources-panel` CSS, HTML, and JS)
- Test: `tests/test_admin_page.py`

**Interfaces:**
- Consumes: `GET /api/admin/usage-sources` (`hidden`, `hidden_at`), `POST /api/admin/usage-sources/{source_id}/hide`, `POST /api/admin/usage-sources/{source_id}/unhide`
- Produces: Admin UI hide/unhide workflow in `#usage-sources-panel`

- [ ] **Step 1: Write failing tests in `tests/test_admin_page.py`**

In `TestUsageSourcesSection`, add `test_hide_filter_controls_and_endpoints(self)` asserting:
- `id="usage-sources-toolbar"` and `data-source-filter="active"` / `data-source-filter="hidden"`
- `id="usage-sources-notice"` and `id="usage-sources-filter-empty"`
- `/hide` and `/unhide` API calls
- `data-source-hide` and `data-source-unhide` action attributes
- `setUsageSourceHidden` (or `hideUsageSource` / `unhideUsageSource`) handler and `已隐藏` / `取消隐藏` copy

- [ ] **Step 2: Run targeted test to verify it fails**

Run: `.venv\Scripts\pytest.exe tests/test_admin_page.py -q`
Expected: FAIL (`AssertionError` on missing toolbar / hide markers)

- [ ] **Step 3: Implement hide/unhide UI in `ai_plan_insight/admin.html`**

1. **HTML (`#usage-sources-panel`)**:
   - Update `.section-desc` to briefly note retired devices can be hidden without affecting historical data.
   - Insert `#usage-sources-toolbar` (`class="price-toolbar"`, `style="display:none;"`) above `.table-scroll` with `.range-pill-group` (`role="tablist"`, `aria-label="用量上报机器筛选"`):
     - `data-source-filter="active"` (`使用中 <span class="pill-count" data-source-filter-count="active">0</span>`)
     - `data-source-filter="hidden"` (`已隐藏 <span class="pill-count" data-source-filter-count="hidden">0</span>`)
   - Add `<p class="muted panel-empty" id="usage-sources-filter-empty" style="display:none;"></p>` and `<div class="panel-foot usage-sources-notice" id="usage-sources-notice" style="display:none;"></div>` below the table (above `#usage-sources-error`).
2. **CSS**:
   - Add minimal styling for `.usage-sources-notice` (compact subtle feedback bar with inline undo link) and ensure `tr.row-hidden .inst-label`, `tr.row-hidden .mono` render muted cleanly.
3. **JS**:
   - Track `let USAGE_SOURCE_FILTER = 'active';` alongside `USAGE_SOURCES`.
   - `updateUsageSourcesSummary(loadError)`: compute `activeSources = USAGE_SOURCES.filter(s => !s.hidden)` and `hiddenCount = USAGE_SOURCES.length - activeSources.length`. Compute `online`, `staleActive`, `staleDismissed`, `authFailed`, `outdatedCount`, and sidebar `badge` solely from `activeSources`. When `USAGE_SOURCES.length === 0`, show `暂无上报机器`; when `activeSources.length === 0 && hiddenCount > 0`, show `0 台使用中 · ${hiddenCount} 台已隐藏`; otherwise append `· ${hiddenCount} 台已隐藏` when `hiddenCount > 0`.
   - `renderUsageSources()`:
     - Split `USAGE_SOURCES` into `activeSources` and `hiddenSources`.
     - If `hiddenSources.length === 0`, reset `USAGE_SOURCE_FILTER = 'active'` and hide `#usage-sources-toolbar`; otherwise show `#usage-sources-toolbar`, update counts and `active` / `aria-selected` states.
     - If `USAGE_SOURCES.length === 0`, show `#usage-sources-empty`, hide table and `#usage-sources-filter-empty`.
     - Otherwise filter list by `USAGE_SOURCE_FILTER`. If the active list is empty (`activeSources.length === 0` while `hiddenSources.length > 0`), hide table and show `#usage-sources-filter-empty` with `'所有设备均已隐藏，可切换到「已隐藏」查看或恢复。'`.
     - Render rows: for hidden rows apply `row-hidden` (no `row-warn`), status `<span class="status-dot" title="已于 ... 隐藏">已隐藏</span>`, actions `详情` + `取消隐藏` (`data-source-unhide`). For active rows keep `详情` + existing stale alert button + `隐藏` (`class="link subtle" data-source-hide`).
     - In `renderUsageSourceDetailRow(s)`: add a meta item `显示状态` (`s.hidden ? '已隐藏（' + formatDateTime(s.hidden_at) + '）' : '正常显示'`).
   - Add `setUsageSourceHidden(sourceId, hidden, btn)` calling `/api/admin/usage-sources/${encodeURIComponent(sourceId)}/${hidden ? 'hide' : 'unhide'}`, reloading sources, and showing undo notice (`已隐藏 {displayName}（历史用量数据不受影响） [撤销]`) on hide or `已恢复显示 {displayName}` on unhide. Clear notice on manual refresh or filter switch.
   - Wire click listeners on `[data-source-filter]` pills.

- [ ] **Step 4: Run targeted tests and verify JS syntax**

Run: `.venv\Scripts\pytest.exe tests/test_admin_page.py -q`
Also check inline JS syntax if Node.js is available (`node --check` on extracted `<script>` block).
Expected: PASS (0 failures, zero JS syntax errors)

- [ ] **Step 5: Commit**

```bash
git add ai_plan_insight/admin.html tests/test_admin_page.py
git commit -m "feat(admin): add hide and unhide controls for usage reporting machines"
```

---

### Task 4: Full Verification, Fresh Code Review, and v0.30.0 Release

- [ ] **Step 1: Run the entire test suite**

Run: `.venv\Scripts\pytest.exe -q`
Expected: All tests pass (0 failures)

- [ ] **Step 2: Independent whole-branch code review**

Dispatch a fresh review subagent to review `git diff 9179a88..HEAD` against the spec and Review Focus; address any Critical/Important findings via TDD.

- [ ] **Step 3: Bump version to `0.30.0`, commit, tag, and push**

1. Update `version = "0.30.0"` in `pyproject.toml`, run `uv lock` to update `uv.lock`.
2. Re-run `.venv\Scripts\pytest.exe -q` to verify green suite after lock update.
3. Commit `chore(release): v0.30.0`, create tag `v0.30.0`, and push `origin main` and `origin v0.30.0`.
