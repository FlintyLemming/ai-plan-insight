# 用量上报机器隐藏功能设计

日期：2026-12-09

## 规模与目标

这是一个小型改动（涉及 `usage_store.py`、`admin_api.py`、`admin.html` 及对应测试），用于在管理页「用量上报机器」中隐藏永久退役、不再使用的设备，消除列表干扰和离线告警，同时**完整保留历史用量数据、不影响看板统计**。

### 目标

- 管理页每台用量上报机器支持一键「隐藏」，并可在「已隐藏」视图中查看详情或「取消隐藏」。
- 已隐藏设备不计入管理页摘要/侧栏角标统计，也不再出现在首页底部的 24 小时离线告警（`GET /api/sources/stale`）中。
- 已隐藏设备若后续意外再次通过 `POST /api/usage/report` 上报，数据正常入库并**自动取消隐藏**。
- `usage_point` 历史数据与看板统计（`query_timeseries`、`list_raw_model_usage`）完全不受影响。

### 非目标与反目标

- 不删除或过滤任何 `usage_point` 历史数据，也不拒绝已隐藏设备的后续上报。
- 不涉及订阅卡片推送源（`source.last_seen IS NULL` 的桩行本就不在用量上报机器列表中）。
- 不纳入配置导入导出备份（隐藏状态属于运行期设备状态，与 `stale_dismissed_at` 一致）。
- 平时没有已隐藏设备时，管理页不增加额外工具栏或视觉噪音；保持现有接口向后兼容。

## 方案对比

- **后端存储**：在 `source` 表新增 `hidden_at TEXT` 列（就地 `ALTER TABLE` 迁移），而非存入 `config_store` 键值表。原因：`source` 表已承载每台机器的 `stale_dismissed_at` 状态，同表存储可让 `upsert_points` 在一次 UPSERT 中原子清零 `hidden_at`，`get_stale_sources` 也能在单个 SQL 条件里排除已隐藏设备，无需跨表同步。
- **前端展示（已选方案 A）**：
  - **方案 A（已选）**：在「用量上报机器」表格上方按需显示「使用中 / 已隐藏」分段切换胶囊（复用同页「模型价格」的 `.range-pill-group`），仅在存在至少 1 台已隐藏设备时出现；点「隐藏」后给出带「撤销」的轻提示。视图隔离彻底、与同页交互一致，平时零占位。
  - **方案 B（放弃）**：在表格底部加折叠展开条（类似 `.prices-more-bar`），展开后在主表下方以置灰行展示。虽便于同屏对比累计用量，但活跃设备与退役设备混在同一张表内不够清爽。

## 具体设计

### 1. 数据库与 Store 层（`ai_plan_insight/usage_store.py`）

- **Schema 就地升级**：`_CREATE_SOURCE` 与 `init_schema` 新增 `hidden_at TEXT`（`NULL` 表示正常显示，非 `NULL` 为带时区 ISO 字符串表示隐藏时间）。
- **自动取消隐藏**：`upsert_points` 的 `ON CONFLICT(source_id) DO UPDATE SET ...` 追加 `hidden_at=NULL`（与 `stale_dismissed_at=NULL` 并列）。
- **离线告警排除**：`get_stale_sources` 查询条件补充 `AND hidden_at IS NULL`。
- **读写方法**：
  - `hide_source(conn, source_id, now) -> bool`：`UPDATE source SET hidden_at = ? WHERE source_id = ?`，返回 `cur.rowcount > 0`（调用方负责 `commit`）。
  - `unhide_source(conn, source_id) -> bool`：`UPDATE source SET hidden_at = NULL WHERE source_id = ?`，返回 `cur.rowcount > 0`（调用方负责 `commit`）。
  - `list_usage_sources`：查询补读 `hidden_at`，每条返回项新增 `"hidden": hidden_at is not None` 与 `"hidden_at": hidden_at`。仍返回全部 `last_seen IS NOT NULL` 的机器，由管理页前端即时切分视图和计算计数。
- `query_timeseries`、`list_raw_model_usage`、`get_source_auth_status` 不做改动。

### 2. API 层（`ai_plan_insight/admin_api.py`）

- `GET /api/admin/usage-sources`：自动透传每条机器的 `hidden` 和 `hidden_at` 字段。
- `POST /api/admin/usage-sources/{source_id}/hide`（需管理员登录）：写入当前带时区 ISO 时间到 `hidden_at`，未找到返回 404（`上报来源 {source_id} 不存在`），成功返回 `{"ok": True}`。
- `POST /api/admin/usage-sources/{source_id}/unhide`（需管理员登录）：清空 `hidden_at`，未找到返回 404，成功返回 `{"ok": True}`。
- `GET /api/sources/stale`（`web.py`）：因 `usage_store.get_stale_sources` 已过滤 `hidden_at IS NULL`，自动排除已隐藏设备，路由本身无需修改。

### 3. 管理页前端（`ai_plan_insight/admin.html`）

- **条件筛选工具栏**：在 `#usage-sources-table` 上方新增 `#usage-sources-toolbar`（复用 `.price-toolbar` + `.range-pill-group`），含 `使用中`（默认）和 `已隐藏` 两个分段标签及数量角标；已隐藏数为 `0` 时隐藏整个工具栏并自动切回「使用中」。
- **行渲染与操作列**：
  - 「使用中」视图：保留「详情」及原有「静默告警 / 恢复告警」，新增「隐藏」按钮（`link subtle`）。
  - 「已隐藏」视图：行使用 `row-hidden` 置灰样式（不加 `row-warn` 离线警告底色），状态列显示 `已隐藏`（tooltip 显示隐藏时间），操作列显示「详情」和「取消隐藏」。
  - 详情抽屉补充「显示状态」字段（`正常显示` / `已隐藏（时间）`）。
- **轻提示与空状态**：
  - 点击「隐藏」或「取消隐藏」后在表格下方显示轻提示，隐藏操作附带「撤销」按钮；操作失败仍沿用 `#usage-sources-error`。
  - 当所有设备均已隐藏且位于「使用中」视图时，空状态提示「所有设备均已隐藏，可切换到「已隐藏」查看或恢复。」而非「还没有收到任何机器的用量上报」。
- **摘要与侧栏角标**：在线、已静默、可更新、离线告警、未认证统计及侧栏角标仅基于未隐藏设备计算；存在已隐藏设备时在面板摘要末尾追加 `· N 台已隐藏`（活跃数为 0 但有隐藏设备时显示 `0 台使用中 · N 台已隐藏`）。

### 4. 留给实现阶段确认的细节

- 轻提示条的具体样式类名与自动清空时机（如刷新/切换视图时清空）、以及按钮禁用态等 UI 细节按现有 `admin.html` 风格统一处理。
- 单元测试覆盖 `test_usage_store.py`、`test_stale_sources.py`、`test_admin_api.py`、`test_admin_page.py`。
