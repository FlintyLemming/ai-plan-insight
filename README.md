# AI Plan Insight

收集各家 AI Coding Plan 用量的获取方式，聚合查看多个 AI 编码订阅的用量和余额信息。

你可以直接部署本项目作为统一用量面板使用，也可以把本项目拉下来给 Coding Agent 直接参考各家 Plan 的用量获取方式。

## 预览

### 订阅用量总览

以卡片形式聚合展示各 AI Coding Plan 的用量、余额和刷新时间，底部附带用量趋势图（默认 90 天，可切换 7 / 30 / 90 天或自定义日期范围）。

![订阅用量面板](docs/screenshot-subscription.png)

### 总模型用量

按供应商汇总各模型的 Token 消耗明细，支持分页浏览历史记录；有逐条原始事件的日期可点击查看小时明细与逐条事件列表。

![总模型用量](docs/screenshot-model-usage.png)

## 支持的服务一览

订阅余额通过「Provider 实例」机制获取。每个实例对应一张卡片，同一服务类型可以配置多个实例（例如两个 Claude 账号各一张卡片）。每个实例的采集模式为 `fetch`（面板主动拉取）或 `push`（本地 Agent 推送）二选一。

| 服务 | `type` | 模式 | 凭据 / 说明 | Agent 项目地址 |
|---|---|---|---|---|
| Codex 中转 | `codex` | fetch | Sub2API，配置 `api_key` + `base_url` | — |
| Sub2API | `sub2api` | fetch | 套餐/余额账号，配置 `api_key` + `base_url` | — |
| New API | `new_api` | fetch | New API / One API 架构站点，配置 `api_key` + `base_url` | — |
| 火山方舟 Coding Plan | `volcengine_ark` | fetch | 配置 `access_key_id` + `access_key_secret` | — |
| GLM Coding Plan (智谱) | `bigmodel` | fetch | 配置 `api_key`，支持历史用量视图 | — |
| GLM Coding Plan 国际版 | `bigmodel_international` | fetch | 配置 `api_key` | — |
| Kimi Coding Plan | `kimi` | fetch | 配置 `api_key` | — |
| 华为云余额 | `huawei_cloud` | fetch | 配置 `user_name` + `access_key_id` + `access_key_secret` | — |
| AIPing | `aiping` | fetch | 配置 `api_key` | — |
| ZenMux | `zenmux` | fetch | 配置 `api_key`（Management API Key），同时获取订阅配额与 PAYG 余额 | — |
| Antigravity | `antigravity` | fetch / push | fetch 模式经 [Antigravity Manager](https://github.com/lbjlaq/Antigravity-Manager) 的 API 获取（`api_key` + `base_url`，可选 `admin_password`）；也可用 push 模式由 Agent 推送。原项目未实现周用量读取，可参考我的 [PR #3185](https://github.com/lbjlaq/Antigravity-Manager/pull/3185)（尚未合并）。push 模式可用 gemini-usage-reporter 从 CLIProxyAPI 读取配额推送 | [Antigravity Manager](https://github.com/lbjlaq/Antigravity-Manager) |
| Cursor | `cursor` | push | 通过 Agent 抓取后推送到面板 | [cursor-usage-agent](https://github.com/FlintyLemming/cursor-usage-agent) |
| Claude 订阅 | `claude` | push | 通过 Agent 抓取后推送到面板 | [claude-sub-agent](https://github.com/FlintyLemming/claude-sub-agent) |
| Grok 订阅 | `grok` | push | 通过 Agent 抓取周配额后推送到面板 | — |
| MiMo Token Plan | `mimo_token_plan` | push | 通过 Agent 抓取后推送到面板 | [mimo-usage-agent](https://github.com/FlintyLemming/mimo-usage-agent) |

此外，「总模型用量」表格的数据独立于订阅余额系统，通过 `POST /api/usage/events`（v0.33.0 新增的 tokscale 原始逐条事件，支持小时/明细下钻）或 `POST /api/usage/report`（旧版日级汇总）接收各模型的 Token 消耗明细，可使用 [ai-usage-agent](https://github.com/FlintyLemming/ai-usage-agent)（`ai-usage-reporter` v0.4.0+）自动抓取并推送。

## 部署

### 拉取镜像

```bash
docker pull ghcr.io/flintylemming/ai-plan-insight:latest
```

### 运行容器

准备一个数据目录（如 `~/ai-plan-insight`），挂载到容器：

```bash
docker run -d \
  --name ai-plan-insight \
  --log-opt max-size=10m \
  --log-opt max-file=3 \
  -p 8000:8000 \
  -v ~/ai-plan-insight:/data \
  -e ADMIN_PASSWORD=换成你自己的密码 \
  ghcr.io/flintylemming/ai-plan-insight:latest \
  python -m ai_plan_insight --web --host 0.0.0.0 --port 8000 --config /data/config.json
```

容器启动后访问 `http://localhost:8000` 查看看板，`http://localhost:8000/admin` 进入管理页（用 `ADMIN_PASSWORD` 登录）。

全部配置与数据都存在 SQLite 数据库 `usage.db` 里，默认生成在 `--config` 指定的同目录（即 `/data/usage.db`）；挂载该目录后重启容器不会丢配置和历史数据。

### Docker Compose

参考 [sample-compose.yaml](sample-compose.yaml)，复制为 `compose.yaml` 后按需修改：

```bash
cp sample-compose.yaml compose.yaml
docker compose up -d
```

### 命令行参数

| 参数 | 说明 |
|---|---|
| `--web` | 以 Web 服务方式运行（默认且唯一模式） |
| `--host` | 监听地址，默认 `127.0.0.1` |
| `--port` | 监听端口，默认 `8765` |
| `--config` | 旧版 `config.json` 的**迁移源**路径；同时决定 `usage.db` 的默认位置。新部署可以指向一个不存在的路径 |
| `--usage-db` | SQLite 数据库路径，默认取 `--config` 同目录下的 `usage.db` |

### 环境变量

| 变量 | 说明 |
|---|---|
| `ADMIN_PASSWORD` | 首次启动时用它初始化管理密码。数据库里已有密码时该变量被忽略（以数据库为准） |
| `ADMIN_PASSWORD_RESET` | 启动时无条件重置管理密码并踢掉所有登录会话。用完请移除该变量并重启 |

未设置管理密码时，管理页会提示「未设置管理密码」，所有管理接口返回 `503`——不存在无密码可访问的窗口。

### 管理页

访问 `http://<host>:<port>/admin`，用 `ADMIN_PASSWORD` 登录后即可维护全部配置，不需要 SSH 到服务器改文件。管理页包含：

- **订阅实例**：新建 / 编辑 / 删除实例，调整排序与启用状态。新建时先选类型，页面会显示该类型的用途说明、支持的模式、以及每个凭据字段的中文标签与获取指引；保存前可以点「测试连接」实际拉一次。
- **用量上报机器**：查看设备在线状态、推送认证、最后上报时间、最近 IP、分时段 Token 统计、历史冻结边界及常用模型。打开机器详情可编辑显示名称，清空后显示设备 ID。也可直接静默或恢复离线告警。
- **事件覆盖率与历史回填**：在「用量上报机器」面板底部展开，查看各来源旧版日汇总（`legacy`）与 tokscale 逐条事件（`events`）的覆盖概览（`legacy_days` / `events_days` / `total_events` / `archived_rows` / `frozen_before` / 最近批次等），点击机器可展开按 UTC+8 日期的逐日明细（`origin`、事件数、归档 legacy 行、当日 Token 与分项），并可对单个日期或全部日期执行事件回滚。
- **模型别名**：把不同来源上报的原始模型 ID 归并到同一个展示名。
- **模型价格**：给上游查不到价的模型手工填单价（USD / 百万 Token），保存后立即生效。
- **推送认证**：`push_auth_secret` 与 `enforce_push_auth`，可一键生成随机 token。
- **显示设置**：配置 push 模式订阅卡片在最后一次推送后多久从面板隐藏（单位小时，最小 0.5），保存后立即生效；fetch 模式卡片不受影响。
- **管理密码**：修改密码，或退出所有设备。
- **导入导出**：整份配置导出为 JSON 备份；导入是整体替换，会二次确认。

实例字段说明：

| 字段 | 必填 | 说明 |
|---|---|---|
| 实例 ID | ✅ | 实例的稳定唯一标识，需匹配 `[A-Za-z0-9._-]+`；push 实例的推送 URL 会用到它。**创建后不可修改**，改名请删除后重建 |
| 类型 | ✅ | 服务类型，取值见上方「支持的服务一览」表，以管理页的类型下拉为准 |
| 模式 | ✅ | `fetch` 或 `push`，只列出该类型支持的选项；只有一种时锁定 |
| 标签 | ✅ | 实例展示标签，卡片标题为 `<服务名> · <标签>` |
| 排序 | ❌ | 卡片显示顺序，数值越小越靠前，默认 `999` |
| 启用 | ❌ | 停用的实例对运行时完全不存在——不拉取、不上卡片、推送到它返回 404 |
| 凭据 | 按类型 | 按所选类型动态渲染，必填项带星号 |

改动在管理页保存后立即生效，不需要重启服务。若某一行配置因为版本升级而变得非法（比如某个类型被移除），该行会在管理页标红并附上原因，其余实例照常工作。

### 从旧版迁移（config.json → 数据库）

从 v0.12 及更早版本升级时不需要任何手工操作：

1. 启动时如果 `--config` 指向的 `config.json` 存在，且数据库里还没有任何配置，面板会自动把 `providers`、`model_aliases`、`push_auth_secret`、`enforce_push_auth` 全部导入数据库。
2. 导入成功后，原文件会被改名为 `config.json.bak`（若该名字已被占用则加时间戳后缀，如 `config.json.bak.20260727-103000`）。
3. 看板与管理页顶部会各显示一条迁移结果提示，包含导入的实例数、别名数、备份文件名，以及因配置非法而被跳过、需要手工重新添加的实例。点「知道了」后不再提示。

几种边界情况：

- **数据库里已有配置**：不迁移、不改名，只在日志里 warning，并在页面顶部常驻提示「检测到 config.json，已忽略，配置以数据库为准」。确认无用后手动删除该文件即可消除提示。
- **`config.json` 解析失败**：不迁移、不改名，页面提示解析错误原文。修好文件后重启，或直接在管理页手工录入。
- **备份改名失败**（只读挂载等）：配置已经进了数据库，不会回滚；日志记 error，下次启动会走「数据库里已有配置」分支，不会重复导入。

[config.json.example](config.json.example) 保留，仅用于从旧版迁移时参考格式，新部署不需要它。

## 数据获取逻辑（订阅余额）

- **fetch 实例**：后台每 30 秒并发刷新所有 fetch 实例，每个实例请求前会先等待 0–3 秒的随机抖动，避免同站点的多个实例每轮同时发起请求。某个实例连续失败时，前两次沿用上一次成功结果，第三次起卡片显示错误信息；单个实例失败不影响其他实例。
- **限流退避**：某个实例返回 HTTP 429 时，该实例会被跳过一段时间（默认 60s、120s、240s… 指数递增，上限 15 分钟；若响应带 `Retry-After` 则以该值为准），期间卡片沿用上一次结果。请求成功后退避状态立即清零。退避只作用于触发限流的实例。
- **push 实例**：数据保留 30 分钟。若 30 分钟内未收到新的推送，对应卡片将从页面消失，直到再次推送。同一类型的多个实例互不覆盖。
- **持久化**：每个实例的最新卡片状态写入 SQLite 快照，重启后自动恢复（push 快照恢复后仍按 30 分钟有效期判断；已从配置中删除的实例不会恢复）。

## 模型价格

「总模型用量」的 USD 成本按每个原始模型 ID 的单价计算，价格自动依次查 LiteLLM → OpenRouter → models.dev，本地缓存 24 小时。三个源都查不到的模型只统计 Token，成本列留空。

供应商自有前缀的模型（`cursor-grok-4.5-high-fast` 这类各家的加速通道、Cursor 的 `cursor-*` 系列）不会出现在任何上游源里，可以在管理页的「模型价格」面板手工补价：

- 面板按最近 90 天的实际用量列出上游查不到价的模型 ID，不需要手抄；已填过价的条目始终留在表里，可以随时改价或清空。
- 单价单位是 **USD / 百万 Token**，与各家定价页一致，可直接照抄。
- 手填价格优先于全部上游源，只对完全相同（忽略大小写）的模型 ID 生效，**不做通配或前缀匹配**——同一系列的加速通道和普通通道价格不同，一条规则盖一片正是要避免的。
- 一行四个价格全部留空并保存 = 删除该条覆盖；只填缓存价、输入和输出都为 0 的条目会被拒绝。
- 价格存在数据库里，保存后立即生效、不需要重启，并且包含在导入导出的备份中（导入是整体替换，导入一份不含 `model_prices` 的旧备份会清空价格表）。

## 时间范围与 90 天说明

- **服务端不清理历史数据**：`usage_point`、`usage_event` 等表都没有 90 天 TTL 或自动清理逻辑；90 天只用于默认展示窗口与「模型价格」面板的待补价统计范围。
- **看板默认 90 天**：用量页默认显示 90 天，可切换 7 / 30 / 90 天，也可用自定义 `from` / `to` 查看任意日期区间（最多 366 天），更早的历史数据同样可以回看。
- **客户端旧版的 90 天窗口**：`ai-usage-reporter` 旧版（v0.3.x）的 `lookback_days` 默认 90，只是每次调用旧 `tokscale graph` 的 `--since` 查询范围，不是本地数据保留，也不会删除服务端数据。v0.4.0 的定时 `run` 改为上报逐条事件，使用 `event_lookback_days`（默认 2 天）；`lookback_days=90` 仅保留给旧日汇总回退路径。
- **能回填到多早**：取决于本机 tokscale 数据源仍保留的原始记录；早于本地原始数据的日期无法补回，详见下方「历史数据回填」。

## API

Web 模式下提供以下接口。

订阅余额：

- `GET /api/usage/v2` — 返回所有实例的卡片数据；未配置或配置无效时返回空数组
- `GET /api/status/v2` — 返回 `enabled`（是否启用）、`last_updated`（最近刷新时间）、`config_error`（顶层配置错误信息）、`instance_errors`（被跳过实例的错误映射，含未知 `type`，余额页上方会提示有几个实例被忽略）
- `POST /api/push/v2/{instance_id}` — 接收 push 实例的用量推送

模型 Token 用量：

- `POST /api/usage/report` — 接收各模型的日级 Token 消耗汇总（旧版链路；已冻结或已有逐条事件的日期会被丢弃）
- `POST /api/usage/events` — 接收 tokscale 逐条事件（v0.33.0 新增；按 `(source_id, event_key)` 幂等，绕过 `frozen_before`，支持 `dry_run` 预演）
- `GET /api/usage/timeseries` — 返回用量趋势数据；`days` 支持 7 / 30 / 90（默认 90，其他值回退 90），也可传 `from` + `to` 自定义日期范围（需同时提供，最多 366 天）；每日附带 `has_events` / `event_count`；支持可重复 `exclude_source_id`
- `GET /api/usage/hourly?date=YYYY-MM-DD` — 返回该日 24 个 UTC+8 小时桶的事件聚合（`date`、`has_events`、`event_count`、`hours[]` 含每小时合计与按模型分项；小时桶按 UTC+8 划分，`ts_ms=0` 的事件归入 0 点）；可选 `source_id` 与可重复 `exclude_source_id`。只读取 `usage_event`，无事件的旧日汇总返回 `has_events=false`
- `GET /api/usage/events?date=YYYY-MM-DD` — 返回逐条事件列表（按 `ts_ms, event_key` 排序，`total` / `limit` / `offset` / `events[]`）；支持 `source_id`、`model_id`、可重复 `exclude_source_id`、`hour`（0–23）、`limit`（默认 200，最大 1000）与 `offset`
- `GET /api/sources/stale` — 列出超过 24 小时未上报的推送来源（Agent 存活告警）
- `POST /api/sources/{source_id}/dismiss-stale` — 关闭某个来源的告警，直到它再次上报
- `GET /api/admin/sources` — 返回各推送来源的认证状态（需登录）
- `GET /api/admin/usage-sources` — 返回各用量上报机器的状态、认证、最近 IP 与统计明细（需登录）
- `PUT /api/admin/usage-sources/label` — 按 `source_id` 保存机器显示名称 `label`，传空字符串可恢复显示设备 ID（需登录）
- `GET /api/admin/usage/events/coverage` — 返回各来源的旧日汇总 / 逐条事件覆盖概览；带 `?source_id=` 时 `sources[]` 收窄为仅该来源，并额外返回该来源按日期升序的逐日明细 `days[]`（需登录）
- `POST /api/admin/usage/events/rollback` — 回滚某来源单个日期或全部日期的事件并恢复归档的 legacy 日汇总（需登录）

事件覆盖率与回滚说明：

- `GET /api/admin/usage/events/coverage`（可选 `source_id`，空串或纯空白视为不过滤，未知来源返回 `404`）响应顶层包含 `source_id`、`sources[]` 与 `days[]`：不传 `source_id` 时 `source_id` 为 `null`、`sources[]` 返回全部已知来源（按 `source_id` 升序）、`days[]` 为空数组；传入 `source_id` 时 `sources[]` 收窄为仅该来源、顶层 `source_id` 回显该值，并额外返回该来源按日期升序的 `days[]`。`sources[]` 字段：`source_id`、`label`、`legacy_days`、`events_days`、`total_events`、`first_event_date`、`last_event_date`、`archived_rows`、`archived_days`、`frozen_before`、`batch_count`、`last_batch_at`、`last_batch_id`；`days[]` 字段：`date`、`origin`（`legacy` 仅旧日汇总 / `events` 逐条事件且无 legacy 历史 / `mixed` 事件 + 已归档或实时的 legacy 历史）、`event_count`、`archived_rows`、五类 token 分项与 `total_tokens`。
- `POST /api/admin/usage/events/rollback` 请求体 `{"source_id": "my-agent", "dates": ["2026-12-18"]}`；`dates` 为 `null` 时回滚该来源全部相关日期（包括仍有 `usage_event`、`origin='events'` 聚合行，或仅剩 `usage_point_archive` 归档 legacy 快照的日期）。对每个目标日期，服务端删除 `usage_event` 与 `origin='events'` 的 `usage_point`，并把该日 `usage_point_archive` 中的 legacy 快照恢复为 `origin='legacy'`（同时清空该日归档），返回 `{"ok": true, "deleted_events": ..., "affected_dates": [...], "restored_points": ..., "deleted_event_points": ...}`（`affected_dates` 为本次处理的日期，按升序排列；显式传入 `dates` 时按传入日期处理）。**不会重置 `frozen_before`**，操作不可撤销，回滚前请按需备份 `usage.db`。

管理接口：`/api/admin/*` 全部需要登录（`GET /api/admin/session` 与 `POST /api/admin/login` 除外）。`GET /api/notices` 与 `POST /api/notices/migration/dismiss` 是公开的只读提示接口，不含任何凭据。只读看板与各推送接口的鉴权方式没有变化。

## 用量推送 (Push API)

对于 `mode` 为 `push` 的实例，由本地 Agent 将用量数据推送到：

```text
POST /api/push/v2/{instance_id}
Authorization: Bearer <push_auth_secret>
Content-Type: application/json
```

`instance_id` 即在管理页创建实例时填写的实例 ID，必须预先创建；请求 body 按实例的 `type` 使用对应的 payload 格式。错误响应：

| 状态码 | 含义 |
|---|---|
| `503` | 订阅余额配置不存在或无效 |
| `404` | `instance_id` 未在配置中声明 |
| `422` | 目标实例是 fetch 实例，或 body 不符合该类型的格式 |
| `401` | 已启用 `enforce_push_auth` 且 token 缺失或错误 |

以下示例中的实例 ID（如 `claude-personal`）请替换为自己配置中的实际 key。

### 推送 Claude 订阅用量（type: claude）

分别传入 `seven_day` 与 `five_hour` 的用量百分比 (`utilization`) 和重置时间 (`resets_at`，ISO8601 字符串，窗口未激活时可为 `null`)；若本地抓取遇到 401 鉴权失效，也可推送 `{"error": "需要重新登录"}`，面板卡片会高亮提示重新登录，直到重新推送正常用量数据。

```bash
curl -X POST http://localhost:8000/api/push/v2/claude-personal \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "seven_day": {
      "utilization": 45.2,
      "resets_at": "2026-07-08T12:00:00Z"
    },
    "five_hour": {
      "utilization": 12.8,
      "resets_at": "2026-07-01T15:00:00Z"
    }
  }'
```

### 推送 Grok 订阅用量（type: grok）

传入周配额（对齐 Grok CLI / pi-grok-cli）：

- `weekly`：用量百分比（`utilization` / `resets_at`），必填
- `plan`：可选订阅档位展示名（如 `SuperGrok`），空白会被忽略

缺 `weekly` 会返回 422。旧 Agent 若仍附带 `monthly` 字段会被忽略。

```bash
curl -X POST http://localhost:8000/api/push/v2/grok-main \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "weekly": {
      "utilization": 45.2,
      "resets_at": "2026-07-10T04:01:09Z"
    },
    "plan": "SuperGrok"
  }'
```

### 推送 Cursor 用量（type: cursor）

传入 `membership`、`autoPercentUsed`、`apiPercentUsed` 和 `billingEnd`。

```bash
curl -X POST http://localhost:8000/api/push/v2/cursor-main \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "membership": "Pro",
    "autoPercentUsed": 45.5,
    "apiPercentUsed": 12.3,
    "billingEnd": "2026-07-01T00:00:00Z"
  }'
```

### 推送 MiMo 用量（type: mimo_token_plan）

卡片标题以配置中的 `label` 为准，body 中的 `provider` 字段不会覆盖它。

```bash
curl -X POST http://localhost:8000/api/push/v2/mimo-main \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "your_user_id",
    "membership_level": "Premium",
    "limits": [],
    "balances": {}
  }'
```

### 推送 Antigravity 用量（type: antigravity）

`windows` 按顺序逐条渲染为进度条，每条是一个模型组的一个配额窗口：

- `group`：模型组短名，卡片上显示为 `{group} 模型 · 5小时/周`（如 `Claude`、`Gemini`）
- `window`：`5h` 或 `weekly`
- `utilization`：已用百分比（0–100）
- `resets_at`：重置时间（ISO8601 字符串），可为 `null`

`plan` 为可选的订阅档位展示名（如 `Google AI Ultra`）。`windows` 为空时返回 422；Agent 侧取数失败时可推送 `{"error": "..."}`，卡片会显示该错误，直到再次推送正常数据。可使用 `gemini-usage-reporter`（经 CLIProxyAPI 读取 Antigravity 账号配额）自动推送。

```bash
curl -X POST http://localhost:8000/api/push/v2/antigravity \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "plan": "Google AI Ultra",
    "windows": [
      {"group": "Claude", "window": "5h", "utilization": 25.0, "resets_at": "2026-11-25T11:21:31Z"},
      {"group": "Claude", "window": "weekly", "utilization": 10.0, "resets_at": "2026-12-02T06:21:31Z"},
      {"group": "Gemini", "window": "5h", "utilization": 0.0, "resets_at": "2026-11-25T11:21:45Z"}
    ]
  }'
```

> 旧版扁平格式（`gemini_3_1_pro_percentage` 等字段）已移除，按旧格式推送会返回 422。

### 推送模型 Token 用量

将各模型的 Token 消耗推送到面板，汇总展示在「总模型用量」表格与趋势/小时图中。可使用 [ai-usage-agent](https://github.com/FlintyLemming/ai-usage-agent) 自动抓取并推送。

模型用量有两个上报接口，共用同一 `push_auth_secret` 与 `Authorization: Bearer`（或 `X-Report-Key`）认证：

- `POST /api/usage/events`（v0.33.0 新增，推荐）：tokscale 原始逐条事件，保留时间戳与逐消息明细，支持小时图/明细下钻、`dry_run` 预演与历史回填，绕过 `frozen_before`。
- `POST /api/usage/report`（旧版）：按日、按模型的汇总数据；已冻结或已有逐条事件的日期会被丢弃（`dropped`），无法用于补写历史。

#### 推送原始事件（POST /api/usage/events）

请求体直接转发 tokscale `events --json` 的逐条事件；字段同时兼容 tokscale 的 camelCase 与服务端 snake_case（见下表「兼容别名」列）。一条事件对应一条消息（或 tokscale 聚合的 `messageCount` 条消息），「总模型用量」的日聚合、小时桶与逐条列表都来自这些事件。

```bash
curl -X POST http://localhost:8000/api/usage/events \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "source_id": "my-agent",
    "batch_id": "backfill-2026-07-01-2026-07-03",
    "dry_run": false,
    "events": [
      {
        "eventKey": "claude:session-abc:msg-1",
        "timestamp": 1783036800000,
        "client": "claude",
        "model": "claude-sonnet-4-5",
        "provider": "anthropic",
        "sessionId": "session-abc",
        "input": 15000,
        "output": 8000,
        "cacheRead": 5000,
        "cacheWrite": 2000,
        "reasoning": 1000,
        "messageCount": 1,
        "cost": 0.0123
      }
    ]
  }'
```

**顶层字段：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source_id` | string | ✅ | 机器的稳定标识，回填时请沿用原值（否则看板按来源汇总会重复计入） |
| `events` | array | ❌ | 逐条事件列表，缺省为 `[]`。空数组且 `dry_run=false` 时不写入或重算事件，但仍会创建/刷新 `source` 行（`last_seen`、IP、版本，并解除静默/隐藏状态）、更新认证状态并写入一条 `event_count=0` 的批次审计行；`dry_run=true` 时不写任何表（包括来源与批次）。客户端 `ai-usage-reporter` 默认按 2000 条 / 2 MB 分批，建议按日期区间分批上报 |
| `batch_id` | string | ❌ | 批次标识，写入 `usage_event_batch` 并在管理端覆盖率中展示；缺省自动生成，复用同一 `batch_id` 会覆盖审计行（不影响幂等） |
| `dry_run` | bool | ❌ | 为 `true` 时只返回逐日/逐模型 diff 预览，不写任何表，默认 `false` |
| `agent_version` / `tokscale_version` / `agent_platform` | string | ❌ | 也可通过 `X-Agent-Version` / `X-Tokscale-Version` / `X-Agent-Platform` 请求头传递 |

**事件字段（`events[]`）：**

| 字段 | 兼容别名 | 类型 | 必填 | 说明 |
|---|---|---|---|---|
| `event_key` | `eventKey` | string | ✅ | 幂等键，1–200 字符；唯一键为 `(source_id, event_key)`，同批重复键 last-wins |
| `ts_ms` | `timestamp` | int | ✅ | Unix 毫秒 UTC（≥ 0）；大于 0 时服务端按 UTC+8 派生日期（忽略传入 `date`），等于 0 时使用 `date` 且归到 0 点（小时桶与事件列表一致） |
| `date` | — | string (YYYY-MM-DD) | 条件 | 仅 `ts_ms=0` 时必填；`ts_ms>0` 时由服务端按 UTC+8 计算 |
| `model_id` | `model` | string | ✅ | 模型标识符；别名归并在查询时进行 |
| `input_tokens` | `input` | int | ✅ | 输入 Token 数 |
| `output_tokens` | `output` | int | ✅ | 输出 Token 数 |
| `cache_read_tokens` | `cacheRead` | int | ❌ | Cache Read Token 数，默认 0 |
| `cache_write_tokens` | `cacheWrite` | int | ❌ | Cache Write Token 数，默认 0 |
| `reasoning_tokens` | `reasoning` | int | ❌ | Reasoning Token 数，默认 0 |
| `message_count` | `messageCount` | int | ❌ | 消息数，默认 1 |
| `cost_usd` | `cost` | float | ❌ | tokscale 上报的原值成本（仅逐条列表展示；日图/成本仍按五类 Token × 定价服务重算） |
| `client` | — | string | ❌ | 客户端类型（如 `claude`、`codex`），默认空串 |
| `provider_id` | `provider` | string | ❌ | 供应商标识 |
| `session_id` | `sessionId` | string | ❌ | 会话标识 |

**写入语义：**

- **幂等与更新**：按 `(source_id, event_key)` 比较事件关键字段（时间、日期、client、模型、provider/session、五类 Token、message_count、cost_usd，不含版本与 `batch_id`）：一致计为 `unchanged` 且不写行；不一致则原地更新并重算受影响日期（跨日修正会同时重算新旧两天；若旧日期因此不再有任何事件且存在归档 legacy 快照，会自动恢复为 `origin='legacy'` 并清空该日归档）。全部 `unchanged` 的批次仍会重算触及日期并刷新来源的最后上报时间/IP/版本（已隐藏或静默的来源会自动恢复）。
- **绕过冻结**：事件写入不受 `frozen_before` 限制，也不修改 `frozen_before`，因此可用于历史回填。
- **归档与替换旧汇总**：某个 `(source_id, 日期)` 首次被事件覆盖时，服务端先把该日 `origin='legacy'` 的 `usage_point` 行快照到 `usage_point_archive`（`reason='replaced_by_events'`，`INSERT OR IGNORE` 只归档一次），再按事件重算 `origin='events'` 的日聚合（替换而非叠加）。此后该日期的旧 `POST /api/usage/report` 上报会被丢弃（响应 `dropped` 计数）。
- **`dry_run` 预演**：`dry_run: true` 返回 `received`、`dates[]`（逐日 `old_total` / `new_total` / `delta_total` 与逐模型 `status`：`new` / `changed` / `removed` / `unchanged`）以及 `summary`（`dates`、`dates_changed`、`old_total`、`new_total`、`delta_total`），不写事件、来源或批次。
- **返回结构**：真实写入返回 `ok`、`dry_run`、`batch_id`、`received`、`inserted`、`updated`、`unchanged`、`dates`；仅在启用自动更新且解析出非空目标版本（`desired_agent_version` / `desired_tokscale_version` 或缓存 manifest 的对应版本至少一个非空）时附带 `update` 提示（含 `agent_version`、`tokscale_version`、`manifest_url`），否则不包含该字段；`dry_run=true` 的响应不含 `update`。

#### 推送日级汇总（POST /api/usage/report）

旧版接口，仅接受按日汇总的 `points`（没有时间戳与小时维度）。

```bash
curl -X POST http://localhost:8000/api/usage/report \
  -H "Authorization: Bearer your-secret-token" \
  -H "Content-Type: application/json" \
  -d '{
    "source_id": "my-agent",
    "reported_at": "2026-07-03",
    "points": [
      {
        "date": "2026-07-03",
        "model_id": "claude-3-5-sonnet",
        "input_tokens": 15000,
        "output_tokens": 8000,
        "cache_read_tokens": 5000,
        "cache_write_tokens": 2000,
        "reasoning_tokens": 1000
      }
    ]
  }'
```

**参数说明：**

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `source_id` | string | ✅ | 机器的稳定标识。显示名称在管理页维护，后续上报保留已保存的名称 |
| `reported_at` | string (YYYY-MM-DD) | ❌ | Agent 运行日期，该日期之前的数据将被冻结（不可修改）；水位只增不减（最多推进到服务器当前 UTC+8 日期） |
| `points` | array | ✅ | Token 用量明细列表；每个出现日期按 `(date, source_id)` 整日替换 |
| `points[].date` | string (YYYY-MM-DD) | ✅ | 用量日期 |
| `points[].model_id` | string | ✅ | 模型标识符 |
| `points[].input_tokens` | int | ✅ | 输入 Token 数 |
| `points[].output_tokens` | int | ✅ | 输出 Token 数 |
| `points[].cache_read_tokens` | int | ❌ | Cache Read Token 数，默认 0 |
| `points[].cache_write_tokens` | int | ❌ | Cache Write Token 数，默认 0 |
| `points[].reasoning_tokens` | int | ❌ | Reasoning Token 数，默认 0 |

`date < frozen_before` 的日期会被丢弃并计入响应 `dropped`；若某日期已有逐条事件（`POST /api/usage/events`），该日的汇总也会被丢弃。需要补写历史或查看小时明细时请改用 `POST /api/usage/events`。

#### 历史数据回填（ai-usage-reporter v0.4.0）

`ai-usage-agent` 的客户端 `ai-usage-reporter` v0.4.0 新增 `backfill` 命令，将本地 tokscale 原始事件按日期区间回填到 `POST /api/usage/events`：

```bash
# 先预演：只返回逐日/逐模型 old/new/delta，不写任何数据
ai-usage-reporter backfill --since 2026-09-14 --until 2026-12-19 --chunk-days 7 --dry-run

# 确认 diff 后正式回填（非交互终端需 --yes）
ai-usage-reporter backfill --since 2026-09-14 --until 2026-12-19 --chunk-days 7 --yes
```

- `--since` / `--until` 为闭区间，默认 `--since 2000-01-01`、`--until` 为今天（UTC+8）；建议显式指定本机 tokscale 仍有数据的最早日期，避免无谓的整库扫描。
- `--chunk-days` 默认 7：按块调用 `tokscale events --since ... --until ...` 并以 `backfill-<since>-<until>` 作为 `batch_id` 上报（单块超过客户端批大小时 HTTP 批追加 `-1` / `-2` 后缀）。
- `--dry-run` 优先于 `--yes`，只做服务端预演并打印差异；真实写入在交互终端会提示确认，在非交互终端必须加 `--yes`。
- 无需重置游标：客户端没有已上报日期游标，重复执行按 `(source_id, event_key)` 幂等，可随时安全重跑。`backfill` 不读写客户端 `state`、不触发自动更新；遇到服务端不支持 events（404）时会直接报错，不会回退到旧 `tokscale graph`。
- 回填时请保持原 `source_id`（换 ID 会被视为新设备，看板跨来源汇总会重复计入），并在操作前备份服务端的 `usage.db`。首次覆盖某日旧汇总时服务端会自动归档为 `usage_point_archive`；若发现异常日期或重复批次，可在管理页「事件覆盖率与历史回填」中对该日期或整个来源执行回滚后再重灌。

若某个来源超过 24 小时未上报，页面会显示 Agent 存活告警，可通过 `POST /api/sources/{source_id}/dismiss-stale` 手动关闭。

## 推送认证

所有推送接口支持 Bearer Token 认证：

```text
Authorization: Bearer <push_auth_secret>
```

为兼容携带 `X-Report-Key` 的客户端，当请求未携带 `Authorization` 头时，服务端会回退校验 `X-Report-Key: <push_auth_secret>`（新接入仍推荐使用标准的 `Authorization: Bearer` 头）。

`POST /api/push/v2/{instance_id}`、`POST /api/usage/report` 与 `POST /api/usage/events` 共用唯一的 `push_auth_secret`，所有 push 实例与模型用量上报使用同一个 token。在管理页的「推送认证」区设置，可一键生成随机值。

`enforce_push_auth` 为 `false`（默认）时，token 缺失或错误的请求仍会被接受，只记录为未认证，便于逐个迁移客户端；全部客户端更新完毕后在管理页勾选「强制校验」，未认证请求将返回 `401 Unauthorized`。

对于模型用量上报，可通过 `GET /api/admin/sources` 查看各来源的认证状态；当所有 `auth_valid` 都为 `true` 时即可放心开启强制校验。
