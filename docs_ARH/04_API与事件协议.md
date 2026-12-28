# ARH API 与事件协议

> 文档版本：v0.2  
> 更新日期：2026-09-07  
> 文档性质：本地 FastAPI 与前端之间的 REST / SSE 契约；字段名、状态枚举、去重和游标以本文为准  
> 产品行为：[《ARH 产品范围与交互规格》](./01_产品范围与交互规格.md)  
> 数据存储：[《数据模型与迁移设计》](./03_数据模型与迁移设计.md)  
> 架构总纲：[《基于 Harness 架构的 ARH 项目说明》](./00_基于Harness架构的ARH项目说明.md)

本文不重新定义产品规则。用户可见状态、排队、停止、三种恢复和模型选择优先级以产品规格为准。表和级联以数据模型为准。本文规定请求如何写、响应如何读、事件如何合并。

当前 `ARH_1` 的 Dashboard API（`repo`、`pr`、单一 `.env` 模型、无取消/游标）视为旧协议，第一阶段结束后前端不得再依赖那些字段。

---

## 1. 通用约定

### 1.1 入口与前缀

| 项 | 规则 |
|---|---|
| 监听 | `127.0.0.1`，默认端口 `2024` |
| 业务 API 前缀 | `/dashboard/api`（保留此前缀，减少无谓改动） |
| 健康检查 | `GET /health`，无前缀，**不要求**令牌 |
| 内容类型 | JSON，`application/json; charset=utf-8` |
| SSE | `text/event-stream`，`event:` + `data:` JSON |
| 时间 | JSON 中的时间用 UTC ISO-8601 字符串；不要用课程版的毫秒时间戳作为主字段。若为兼容短暂保留 `createdAt` 毫秒，必须同时提供 ISO 字段 |
| ID | 与数据库相同的 UUID 字符串 |
| 路径 | 请求可传用户输入路径；响应里的项目根为规范化绝对路径。工具和 Diff 中的文件用项目相对路径 |

开发时 Vite（`3000`）将 `/dashboard/api` 与 `/health` 代理到后端。正式使用时由同一源提供界面，避免跨端口。

### 1.2 本地身份校验

第一阶段固定使用 **Bearer 令牌**，不实现 Cookie 登录或免鉴权领令牌接口。CORS 不能代替认证，回环来源也不能单独证明请求来自 ARH 界面。

1. 后端取得单实例锁后，用密码学随机源生成至少 32 字节的随机令牌。写入仅当前 Windows 用户可读的 `{ARH_DATA_DIR}/runtime/session-token`，每次启动轮换，退出清理；不得写入业务库、日志或项目。
2. 启动器在健康检查后读取文件，打开 `http://127.0.0.1:<界面端口>/#arh_token=<token>`。fragment 不作为 HTTP 请求发送；前端启动的第一步把令牌保存到当前标签页 `sessionStorage`，立即用 `history.replaceState` 移除 fragment，再挂载应用。禁止打印完整启动 URL、将它放入查询参数或加载会读取 fragment 的第三方脚本。
3. 前端所有 `/dashboard/api/**` 请求携带 `Authorization: Bearer <token>`。POST SSE 与 GET live 都用支持请求头的 `fetch` 读取流，不使用无法设置该请求头的原生 EventSource。刷新复用当前标签页令牌；新标签页缺少令牌、或后端重启导致 401 时提示通过启动器重新打开。
4. `GET /dashboard/api/session` 同样要求 Bearer，只返回 `{ "ok": true }`，不发放令牌、不设置 Cookie。脚本从受保护文件读取令牌并使用相同请求头；浏览器不直接读取本地文件。
5. 后端仅监听回环地址，校验实际对端、允许的 `Host` 和请求中的 `Origin`。第一阶段界面地址统一使用 `127.0.0.1`；允许来源为配置派生的后端同源地址及开发 Vite 地址（默认 `http://127.0.0.1:3000`）。有 Origin 时必须精确匹配，拒绝 `null` 与通配符；脚本可不带 Origin，但仍必须有有效 Bearer。Vite 转发 Authorization 并使用允许的后端 Host；不信任浏览器可伪造的转发来源头。

已有实例的 `/session` 能用当前数据目录中的令牌验证成功时，启动器直接重新打开该实例的授权地址，不再启动后端，也不接管或关闭其进程。已有实例与当前配置不符、令牌校验失败或端口被其他程序占用时明确报错，不猜测其他实例的数据目录或结束未知程序。关闭本次仅用于打开网页的启动器不影响原实例。

无令牌或无效令牌返回 401；Host / Origin 不匹配返回 403，均不执行任何业务动作。`GET /health` 无令牌，仅返回应用名、就绪状态和存储是否可用；不暴露用户数据绝对路径。静态资源不要求令牌。

### 1.3 错误包

失败时 HTTP 状态码 + JSON：

```json
{
  "error": {
    "code": "project_path_overlap",
    "message": "该目录位于已有项目内，请打开已有项目。",
    "details": {}
  }
}
```

`message` 可直接给用户看，使用中文。`details` 可含路径、`project_id` 等非敏感字段。任何错误、日志和事件都不得包含 API Key 正文或凭据文件内容。

| HTTP | 何时 |
|---|---|
| 400 | 参数不合法、空文本、路径格式错误 |
| 401 | 令牌无效 |
| 403 | Host / Origin 不允许或明确授权不足 |
| 404 | 资源不存在 |
| 409 | 与当前状态冲突（活动运行、重复提交、不可归档、模型不可用等） |
| 422 | 路径存在性、目录类型、无法访问等校验失败 |
| 501 | 第一阶段明确不做的接口（例如撤销） |
| 503 | 后端正在关闭或数据目录不可写 |
| 500 | 未归类的持久化或内部错误；当前操作必须视为未成功 |

删除的 202 是“已接受但清理未完成”，不属于上述失败码；具体语义见第 5.4 节，不能将它映射为删除成功。

常用 `code`：

```text
invalid_request
empty_content
unauthenticated
not_found
conflict_active_run
thread_busy
project_archived
project_path_missing
project_path_not_dir
project_path_denied
project_path_duplicate
project_path_overlap
project_path_forbidden_internal
project_target_exists
project_busy
model_not_usable
model_in_use
folder_pick_cancelled
idempotency_mismatch
run_not_live
not_implemented
storage_failed
deletion_pending
continue_not_latest
plan_not_confirmable
plan_scope_unclear
file_write_not_confirmable
origin_denied
github_not_configured
github_permission_denied
github_result_unknown
```

文件夹选择窗口被用户取消：返回 200，`{ "cancelled": true }`，不要当成错误。

### 1.4 提交去重

所有“会创建运行”的 POST 必须带 `client_request_id`（UUID）。同一 ID 重复提交：

- 已接受同一意图：返回同一 `thread_id` / `run_id`，不创建第二轮；若原 POST SSE 已结束，引导用 GET 事件/重连，而不是再跑一遍 Agent。
- 同一 ID 但正文或项目不一致：`409 idempotency_mismatch`。

前端在点击发送时生成 ID，重试必须复用。没有收到接受事件时，先用 `GET /runs/by-request/{client_request_id}` 查询。该接口返回与 `GET /runs/{run_id}` 相同的运行对象，尚未找到时返回 404。多标签页：以后端是否已有该会话的活动运行为准，第二个活动运行返回 `409 thread_busy`。

请求已写入 `runs` 行之前失败，视为未接受，前端可保留输入再发（需新的或相同的 `client_request_id` 视是否曾收到 `run_accepted` 而定）。是否接受以是否返回过 `run_accepted` 或 GET 能读到对应 `run_id` 为准，不以 SSE 是否读完为准。

---

## 2. 健康检查与会话

### `GET /health`

```json
{
  "ok": true,
  "name": "ARH",
  "store_ok": true
}
```

可含数据目录是否可写的布尔值，不返回目录正文、密钥或旧服务凭据字段。启动器只依赖本接口。

### `GET /dashboard/api/session`

携带 Bearer 的本地身份探活，成功返回 `{ "ok": true }`；无登录、无账号、无 Cookie。不要再提供课程版 `GET /me` 的 Slack/管理员字段作为产品契约。

---

## 3. 项目

项目对象：

```json
{
  "project_id": "…",
  "name": "my-app",
  "root_path": "D:\\Code\\my-app",
  "status": "active",
  "default_model_profile_id": null,
  "path_accessible": true,
  "created_at": "…",
  "updated_at": "…",
  "archived_at": null
}
```

`path_accessible` 为当前探测结果，不写入历史 Diff。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/projects?status=active\|archived\|all` | 默认 `active` |
| POST | `/projects/browse` | 打开原生文件夹窗口 |
| POST | `/projects` | 登记或新建 |
| GET | `/projects/{project_id}` | 详情 |
| GET | `/projects/{project_id}/rules?path=...` | 查看目标路径适用的 `AGENTS.md` 来源，省略路径则查项目根目录 |
| GET | `/projects/{project_id}/environment` | 读取 Windows Python、Node 包管理器和测试入口的识别结果 |
| GET | `/projects/{project_id}/memory` | 查看项目长期记忆正文、启用状态和版本 |
| PATCH | `/projects/{project_id}/memory` | 编辑 Markdown、清空或修改启用状态 |
| PATCH | `/projects/{project_id}` | 改显示名或项目默认模型 |
| POST | `/projects/{project_id}/relink` | 重新绑定路径 |
| POST | `/projects/{project_id}/archive` | 归档（产品“移除”） |
| POST | `/projects/{project_id}/restore` | 恢复 |

第一阶段不提供硬删除项目。总纲中的 `DELETE /projects/{id}` 若保留，行为必须与 archive 相同，不得删磁盘。

### `GET /projects/{project_id}/rules`

第二阶段 WP-2A 新增。查询参数 `path` 接受项目相对路径或 `/project` 虚拟路径。目录路径可加末尾斜杠，便于查询尚未创建的目录。响应的 `rules` 数组按根目录到目标目录顺序返回，每项包含 `path`、`scope` 和 `status`。状态为 `loaded`、`unreadable`、`too_large` 或 `outside_scope`。没有适用来源时返回空数组。接口仅返回来源和状态，规则正文由运行时加载。

### `GET /projects/{project_id}/environment`

返回 `python`、`node` 和 `tests`。项目环境和命令执行使用同一解析器。命令已解析时，工具事件可包含 `cwd`、`executable`、`environment_source` 和 `entrypoint`。

### `GET /projects/{project_id}/memory` 和 `PATCH /projects/{project_id}/memory`

响应包含 `enabled`、`revision`、`content` 和 `updated_at`。修改时传入当前 `revision`，以及至少一个字段 `content` 或 `enabled`。传入 `content: ""` 可清空。版本已变更时返回 HTTP 409 和 `memory_revision_conflict`。关闭后，后续运行不加载、不开放读取也不更新项目记忆。

### `POST /projects/browse`

```json
{ "purpose": "existing" }
```

`purpose`：`existing`（登记已有）或 `parent`（新建时选父目录）。成功：`{ "cancelled": false, "path": "D:\\Code\\my-app" }`。用户关闭窗口：`{ "cancelled": true }`。

### `POST /projects`

登记已有：

```json
{ "action": "register", "path": "D:\\Code\\my-app", "name": "my-app" }
```

`name` 可空，默认取文件夹名。成功 201 + 项目对象。若 `root_path_key` 已存在：

- 原项目 `active`：`409 project_path_duplicate`，`details.project_id` 指向已有项目；
- 原项目 `archived`：`409 project_path_duplicate`，并标明可恢复。

新建空目录：

```json
{ "action": "create", "parent_path": "D:\\Code", "folder_name": "new-app", "name": "new-app" }
```

`folder_name` 只能是单层名称。目标已存在：`409 project_target_exists`，引导改用 register。目录已创建但登记失败：`500 storage_failed`，`details.path` 给出真实位置，不自动删除该目录。

重叠、内部目录：`422` + 对应 code。

### `PATCH /projects/{project_id}`

```json
{ "name": "新名称", "default_model_profile_id": "…" }
```

`default_model_profile_id` 可显式 `null` 以清除项目默认。不改磁盘文件夹名。

### `POST /projects/{project_id}/relink`

```json
{ "path": "E:\\moved\\my-app" }
```

有活动运行：`409 project_busy`。路径校验失败：`422`。成功后历史会话仍属该 `project_id`。

### 归档 / 恢复

有活动运行禁止归档。归档后 POST 消息返回 `409 project_archived`。恢复时路径不可用：项目仍为 archived 或恢复失败并给出重新绑定，不在旧路径建空目录。

---

## 4. 模型配置

档案对象（响应永不含密钥）：

```json
{
  "profile_id": "…",
  "name": "DeepSeek 兼容",
  "provider": "custom",
  "protocol": "openai_chat_completions",
  "base_url": "https://api.example.com/v1",
  "model": "deepseek-v4-pro",
  "has_api_key": true,
  "api_key_hint": "sk-...abcd",
  "capabilities": {
    "text": true,
    "streaming": true,
    "tools": true,
    "images": false,
    "reasoning": false,
    "usage": false
  },
  "request_options": {},
  "test_status": "passed",
  "deletion_pending": false,
  "deletion_error": null,
  "test_detail": {
    "text": { "ok": true },
    "streaming": { "ok": true },
    "tools": { "ok": true }
  },
  "created_at": "…",
  "updated_at": "…"
}
```

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/model-profiles` | 列表 |
| POST | `/model-profiles` | 新建，默认 `test_status=untested` |
| PATCH | `/model-profiles/{profile_id}` | 编辑 |
| POST | `/model-profiles/{profile_id}/copy` | 复制非敏感字段 |
| POST | `/model-profiles/{profile_id}/test` | 连接测试 |
| GET | `/model-profiles/{profile_id}/references` | 删除前读取 `global_default`、`project_ids`、`thread_ids` 和 `active_run_ids` |
| DELETE | `/model-profiles/{profile_id}` | 删除 |
| GET | `/settings` | 全局默认等 |
| PATCH | `/settings` | `{ "default_model_profile_id": "…" }` |

新建 / 编辑请求：

```json
{
  "name": "…",
  "provider": "openai",
  "base_url": "https://api.openai.com/v1",
  "model": "gpt-5",
  "api_key": "sk-…",
  "clear_api_key": false,
  "request_options": {}
}
```

规则：

- `provider=openai` 时可省略 `base_url`，后端填官方地址。
- `protocol` 第一阶段只接受 `openai_chat_completions`，或由后端固定写入。
- PATCH 时 `api_key` 缺省或空字符串 = 保留原凭据；`clear_api_key: true` 才清除。
- 复制接口不返回、不复制密钥；新档案 `has_api_key=false`，调用方再 PATCH 密钥或声明无鉴权后再测。
- 改 `base_url` / `model` / 密钥后 `test_status` 回到 `untested`，`capabilities` 中的能力位清为 false。
- 删除时若被活动运行使用：`409 model_in_use`。被默认引用时在 `details` 列出，需先改绑。

档案删除沿用第 5.4 节的可重试清理语义：清理完成 204，已标记但凭据或业务行未清完 202；删除中不可选择、编辑或测试。只清会话引用可 PATCH thread，无需运行任务，见第 5.1 节。

编辑参数、测试写回与接受运行时取快照使用同一档案锁；测试结果仅对应测试开始时那版完整配置，配置改变后不写回过期成功结果。已接受运行固定全部 `request_options` 和本轮内存凭据，排队启动时不重读最新档案；服务端拒绝本轮凭据时按真实错误失败。

### `POST .../test`

对当前已保存凭据发起少量请求，不读用户项目。响应：

```json
{
  "test_status": "failed",
  "test_detail": {
    "text": { "ok": true },
    "streaming": { "ok": true },
    "tools": { "ok": false, "message": "该模型未返回工具调用" }
  },
  "usable_for_agent": false
}
```

三项都 `ok` 才 `test_status=passed` 且 `usable_for_agent=true`。仅文本成功不得标为可用于 Agent。

### 解析当前使用的模型

会话详情和发送前校验使用同一优先级：会话 `model_profile_id` > 项目默认 > 全局默认。响应中带：

```json
{
  "resolved_model": {
    "profile_id": "…",
    "name": "…",
    "model": "…",
    "source": "thread"
  }
}
```

`source`：`thread` / `project` / `global`。三者皆无或档案不可用：发送返回 `409 model_not_usable`，不静默换模型。课程版 `GET /options` 不再作为产品接口。

第一阶段不提供主 Agent / 子 Agent / 意图分类分模型的字段。

---

## 5. 会话与发送

### 5.1 查询

`GET /threads?project_id=…`

列表项不含完整 messages、不含大段事件。包含：`thread_id`、`project_id`、`title`、`latest_run_id`、`latest_run_status`、`updated_at`、`resolved_model`、`deletion_pending`、`deletion_error` 摘要。按 `updated_at` 降序；删除未完成的记录保留占位。

`GET /threads/{thread_id}`

```json
{
  "thread_id": "…",
  "project_id": "…",
  "title": "…",
  "model_profile_id": null,
  "resolved_model": {},
  "latest_run_id": "…",
  "latest_run_status": "completed",
  "deletion_pending": false,
  "deletion_error": null,
  "messages": [
    {
      "message_id": "…",
      "run_id": "…",
      "step_id": "message:…",
      "seq": 3,
      "message_index": 0,
      "author": "user",
      "content": "…",
      "created_at": "…",
      "complete": true
    }
  ],
  "runs": [
    {
      "run_id": "…",
      "status": "completed",
      "task_kind": "coding",
      "permission_mode": "write",
      "created_at": "…",
      "finished_at": "…"
    }
  ],
  "latest_plan": {
    "plan_id": "…",
    "run_id": "…",
    "status": "ready",
    "plan_text": "…",
    "can_implement": true
  }
}
```

`messages` 来自 `run_events` 的消息累计状态，按运行接受顺序及 `message_index` 排序；每条消息的 ID、正文、完成标记与 SSE 一致。这里只提取消息对象，不把工具日志拼进正文。工具过程通过 `GET /runs/{run_id}/events` 加载。`latest_plan` 无则 `null`。Checkpoint 供 Agent 提取上下文，不作为界面历史数据源。

`PATCH /threads/{thread_id}` 请求 `{ "model_profile_id": null }` 清除覆盖，具体 ID 则改绑可用档案，省略不变。该接口只改会话设置，不发起模型调用，不要求项目目录可访问，归档项目也可清引用；有活动运行返回 `409 thread_busy`，删除中返回 `409 deletion_pending`。新引用不能指向删除中的档案。

`latest_plan.can_implement` 只在最新方案来自已完成规划，且之后没有其他规划或写入运行时为 true。旧方案仍可阅读。确认涉及需求变更时，先调整方案或发起明确的独立编码任务。

打开仍存活的运行：先 GET thread 与 events，再按第 7 节重连，不要再 POST 一条相同消息。

### 5.2 发送

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/threads/stream-message` | 当前项目下首条消息；接受后创建 thread + run |
| POST | `/threads/{thread_id}/stream-message` | 已有会话下一轮 |

请求体：

```json
{
  "content": "给登录接口补测试",
  "project_id": "…",
  "model_profile_id": null,
  "client_request_id": "…"
}
```

- 新会话：`project_id` 必填。`thread_id` 由后端生成。
- 已有会话：以路径中的 thread 为准，忽略把会话改绑到其它项目的企图。
- `model_profile_id`：省略表示保留会话覆盖，新会话则无覆盖；显式 `null` 清除覆盖并跟随项目/全局默认；具体 ID 写入会话覆盖。发送接受事务成功后才更新覆盖，校验失败不得改变已有选择。本轮与后续未再修改选择的运行都使用此规则，不实现仅本轮临时覆盖。
- `content` 去空白后为空：`400 empty_content`。
- 第一阶段不接受 `images`、`repo`、`effort`。有这些字段可忽略或 400，但不得再走 Gitee。

HTTP 200 且 `Content-Type: text/event-stream` 表示开始推流，**不等于**运行已结束。流的第一条业务事件必须是 `run_accepted`（见第 6 节）。在此之前若校验失败，不要升级成 SSE，直接返回 4xx/409。

校验包括：项目存在且 active、路径仍可访问、模型 `usable_for_agent`、会话无活动运行、会话及模型不在删除中、令牌有效。写任务可在只读进行时被接受并进入 `queued`，不是 409。接受事务同时持久化 run、接受确认、稳定 ID 的用户消息和会话设置；不能等模型开始响应才保存用户输入。

同一会话已有活动运行：`409 thread_busy`。

在现有会话发送“确认创建”或“确认改写”时，后端优先使用最近一轮已完成的只读运行记录的 `file_write_proposal`。提案含 `/project/` 下单个文件的操作、路径和写入要求。旧会话可从上轮已完成答复中的明确单文件操作恢复。缺少唯一目标或操作不匹配时返回 `409 file_write_not_confirmable`，可带上文件路径和内容重新发送。

### 5.3 继续任务

`POST /threads/{thread_id}/continue`

```json
{
  "content": "从上次中断的地方继续，先检查测试是否跑过",
  "from_run_id": "…",
  "model_profile_id": null,
  "client_request_id": "…"
}
```

`from_run_id` 必须等于该会话的 `latest_run_id`，且状态为 `interrupted` / `failed` / `cancelled`；更早运行返回 `409 continue_not_latest`。此检查与同会话活动运行检查在接受事务的同一临界区完成。成功后创建新 `run_id`，`parent_run_id=from_run_id`，原运行状态不变。响应同样是 POST SSE，首事件 `run_accepted`。

继续的本轮指令明确要求只读或先出方案时，按只读运行接受，沿用上轮上下文。明确要求创建或改写项目文件时，新运行按编码任务接受，上轮权限保持原记录。

只把上轮已确认消息、计划、工具结果及不确定步骤说明作为新运行输入，重新检查文件与远程操作结果；不恢复旧进程、pending writes 或待执行工具队列。LangGraph 执行键使用新 `run_id`，业务会话归属不变，详见数据模型第 5.1 节。正常发送“继续”也使用相同关联与校验。上轮已完成时，以“继续”开头且明确要求写入项目文件的新消息按普通编码请求处理。

模型或路径不可用时先 409/422，不静默换模型、不自动重放未确认的命令。

### 5.4 删除会话

`DELETE /threads/{thread_id}`：有活动运行返回 `409 thread_busy`。未能写入删除标记返回 500，保留原记录且不开始清理；已接受删除先持久化 `deletion_pending=true`，然后按数据模型第 6 节清 Checkpoint、产物和业务行。

全部完成返回 204；尚未清完返回 202 + `{ "thread_id": "…", "deletion_pending": true, "deletion_error": "脱敏原因或 null" }`。GET thread 此时只返回元数据及删除状态，messages/runs 内容不再作为完整历史提供；子资源读取和新任务返回 `409 deletion_pending`。前端保留清理占位和重试入口，不能显示删除成功或声称可撤销删除。再次 DELETE 或后端下次启动幂等重试，不另外建立后台任务服务。

---

## 6. POST SSE 事件

编码：`event: <name>\ndata: <json>\n\n`。

每条业务事件 JSON 至少含：

```json
{
  "event_id": "…",
  "seq": 1,
  "step_id": "accepted",
  "kind": "run_accepted",
  "project_id": "…",
  "thread_id": "…",
  "run_id": "…"
}
```

除 `stream_end` 外，所有业务事件必须先落库再推送，`seq` 与 `run_events.seq` 一致，从 1 起递增；状态覆盖保留稳定 `step_id`，每次修订生成新 `event_id`。客户端按 `(run_id, step_id)` 对象比较序号、替换累计状态，不把另一个对象的较小序号当作过期。整个快照合并后才更新 run 的重连游标。不同运行的数据不得混入另一会话。

REST 返回的每个事件也采用同一 JSON 包，包含 `kind` 及表中的业务字段；SSE 的 `event:` 等于 `kind`。服务端把数据库 `payload` 的字段展开到事件 JSON，避免前端实现两套合并器。

### 6.1 事件一览

| event | 何时 | 主要字段 |
|---|---|---|
| `run_accepted` | 写入运行记录之后立刻 | `status`（`queued` 或 `running`）、`task_kind`、`permission_mode`、`queued_reason`、`model_snapshot` 非敏感摘要 |
| `run_status` | 状态变化 | `status`、`queued_reason`、`error` |
| `user_message` | 确认本轮用户输入 | `message_id`、`message_index`、`author: "user"`、`content`、`created_at`、`complete: true` |
| `message_start` | 一条助手消息开始 | `message_id`、`message_index`、`author: "agent"`、空 `content`、`created_at`、`complete: false` |
| `text_delta` | 合并后的累计正文 | 同消息全部字段，`mode` 固定 `replace`；`complete` 表示该消息是否正常结束 |
| `todo_delta` | 任务清单 | `step_id`、`todos`: `[{ "content", "status" }]` |
| `plan_ready` | 规划运行写出方案 | `plan_id`、`plan_text` |
| `file_write_proposal` | 只读 Agent 记录待用户确认的文件操作 | `action`、`file_path`、`requirements` |
| `tool_start` | 工具或命令开始 | `step_id`、`name`、`title`、`input` 摘要 |
| `tool_progress` | 可选累计输出 | `step_id`、`name`、`title`、`input` 摘要、累计 `output`、`truncated` |
| `tool_end` | 工具结束 | 保留开始/进度字段，加 `status`、`exit_code`（命令类）；远程写入结果不确定时附 `result_unknown: true` |
| `subagent_status` | 子 Agent | `step_id`、`name`、`status` |
| `diff_summary` | 变更采集有进展或完成 | `change_set_status`、文件数、增删行；完整文件列表以 REST Diff 为准 |
| `run_terminal` | 运行进入终态 | `status`：`completed` / `failed` / `cancelled` / `interrupted`，以及 `error` |
| `stream_end` | 本条 HTTP SSE 正常结束 | `run_id`、`cursor`；仅传输控制，无 `event_id` / `seq` / `step_id`，不落库，不表示任务成功 |

不要发送：

- 把内部英文过程写成助手 `text_delta` 的占位句（例如当前课程版“正在理解需求并准备仓库上下文”）。等待用 `run_status` 表达。
- 未实现的推理过程伪卡片。
- 未采集的 token/耗时数字。
- `pr`、`branch` 作为任务完成标志。
- 用 `done` 同时表示“HTTP 结束”和“任务成功”。任务终态只用 `run_terminal`。

首期所有 `text_delta.mode` 固定 `replace`，不实现 append。正文按约 200 字符或最多 500ms 合并后提交，前端始终覆盖该消息全文；重新收到同一状态不会重复正文。消息正常结束时最后一次 replace 标 `complete=true`，中断或失败保留未完成标记。消息创建序号与 ID 不因正文更新而改变。

工具步骤必须复用 `step_id`。禁止“一个一直转圈的旧卡片 + 另一个完成卡片”。

命令类 `tool_*` 应包含实际命令、工作目录（项目相对或标注为项目根）、可展示输出、退出码。输出超限时 `truncated=true`，不得把截断显示为完整成功日志。

### 6.2 与课程版事件的替换关系

| 课程版 | ARH |
|---|---|
| `thread_snapshot` / `thread_done` | `run_accepted` + `run_status` + `run_terminal` |
| `user_message` | 保留，必须带 `run_id` |
| `message_start` / `text_delta` | 保留，必须带 `run_id` / `message_id` |
| `todo_delta` | 保留 |
| `error` + `done` | 可恢复错误进 `tool_end`；运行失败进 `run_terminal`；HTTP 结束用 `stream_end` |
| 默认仓库 / `pr` 字段 | 删除 |

---

## 7. 运行 REST、停止与重连

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/runs/{run_id}` | 运行元数据 + 模型快照摘要 |
| POST | `/runs/{run_id}/cancel` | 取消等待或停止执行 |
| GET | `/runs/{run_id}/events?after_seq=0` | 已持久化事件，按 `seq` 升序 |
| GET | `/runs/{run_id}/live?after_seq=0` | 先补累计状态再订阅的 GET SSE；已终态也返回最终补齐流 |
| GET | `/runs/{run_id}/diff` | 本轮变更 |
| POST | `/runs/{run_id}/revert` | 第一阶段 **501 not_implemented** |

### 7.1 取消

`POST /runs/{run_id}/cancel` → 200 + 当前运行对象。

- `queued`：变为 `cancelled`，不执行，无文件修改。
- `running`：变为 `cancelling`，后端停模型、后续工具、进程树、子 Agent；完成后 `cancelled`。
- 已终态：返回当前终态，不报错成“停止成功的假象”，也不新开运行。
- 无法确认：保持 `cancelling` 或返回明确错误；前端不得仅因 POST SSE 断开就显示已停止。

清理完成前不释放项目占用，其它任务不得开始。

模型与 HTTP 调用需关闭可取消的流/连接，并检查本轮取消信号；若底层同步请求只能等待超时，保持 cancelling 直到该调用实际退出，不能仅取消外层 Future 就释放资源。远程写请求已经发出但结果无法确认时保留 `result_unknown`，取消不表示远程操作被撤销。

### 7.2 事件查询

`GET /runs/{run_id}/events?after_seq=12`

```json
{
  "run_id": "…",
  "status": "running",
  "events": [
    {
      "event_id": "…", "seq": 40, "kind": "text_delta",
      "project_id": "…", "thread_id": "…", "run_id": "…",
      "step_id": "message:…", "message_id": "…", "message_index": 1,
      "author": "agent", "content": "该消息已保存的累计正文",
      "created_at": "…", "mode": "replace", "complete": false
    }
  ],
  "cursor": 40,
  "live": true
}
```

`after_seq` 为客户端已合并的游标，返回当前累计状态中严格大于它的记录，按 seq 升序。`events`、`status`、`cursor` 在同一 SQLite 读事务读取；`cursor` 是该快照覆盖的 `runs.last_seq`，不是下一序号。后续直接传 `after_seq=40`，不要减 1。无新状态返回空数组与当前 cursor。

每个消息/步骤只有最后状态，因此序号可有间隔，不能把间隔当成漏包。`live=true` 表示仍有受管活动运行；终态为 false。游标小于 0 或大于当前 last_seq 返回 `400 invalid_request`，前端可重新从 0 获取状态，不创建新任务。

### 7.3 重连仍存活的运行

1. GET thread 和 `GET /runs/{run_id}/events?after_seq=0`，合并已保存状态并记录 cursor。
2. 若 live 为 true，用 Bearer 打开 `GET /runs/{run_id}/live?after_seq=<cursor>`；此接口自身也负责补齐查询与连接建立之间的状态。
3. 后端使用本轮同一事件锁串行化“落库并通知”与“登记订阅并读取补齐快照”：锁内登记订阅、读取截至 cursor 的补齐状态，解锁后先发送补齐，再发送队列中超过该快照 cursor 的更新。数据库事务不跨网络发送持有。
4. 客户端按对象序号合并；重复状态可丢弃，不能丢掉订阅交接期间的新状态。慢连接的有界队列超限时关闭连接，由客户端再次补齐，运行仍继续。

`/events` 是 JSON；`/live` 始终是 SSE，不根据终态改回 JSON。若建立 live 时运行已结束或已中断，发送游标之后的最终累计状态，随后 `stream_end` 携带最终 cursor；如终态已被客户端收过，可直接 stream_end。资源从未存在才返回 404。`/events` 的 `live=false` 与状态也必须反映这一终态。

不因重连创建新 run 或重复用户输入。后端重启后旧 Bearer 失效，用户从启动器重新打开界面后恢复历史及中断状态。

浏览器关闭不调用 cancel。只有用户点停止才 POST cancel。

### 7.4 Diff

`GET /runs/{run_id}/diff`

```json
{
  "run_id": "…",
  "status": "ready",
  "baseline_kind": "git",
  "coverage_note": null,
  "files": [
    {
      "path": "src/app.py",
      "change_type": "modified",
      "additions": 10,
      "deletions": 2,
      "content_kind": "text",
      "diff_text": "@@ …",
      "skip_reason": null
    }
  ]
}
```

`status`：`pending` / `ready` / `failed` / `empty`。`pending` 不得显示成“没有变更”。`empty` 表示已收集且确无文件变化。二进制或超限：`content_kind` + `skip_reason`，不给假文本 Diff。

---

## 8. 前端合并规则

1. 所有流式与历史工具卡片以 `run_id` 为桶，再以 `message_id` / `step_id` 合并。
2. 切换会话不停止原运行；侧栏用各 thread 的 `latest_run_status`。当前视图只渲染当前 `thread_id` 的事件。
3. 收到 `user_message` 后，用 `message_id` 合并发送中的暂存气泡，禁止两份相同用户消息。
4. `text_delta` 只有 `replace`，按消息 ID 替换累计正文。历史与实时使用相同 ID、索引和对象序号；禁止按正文去重或按长度过滤短回复。
5. 运行中禁用发送；只提供停止或取消等待（`queued` 时 cancel 即取消等待）。
6. 产品状态字直接使用后端枚举，不再映射成 ARH_2 的 `idle` / `finished` / `error` 作为唯一状态。若组件内部仍有旧枚举，适配层必须可逆且不丢 `queued` / `cancelling` / `interrupted`。

---

## 9. 模型接入（协议层）

第一阶段只使用 OpenAI Chat Completions（官方或自定义 Base URL）。适配器负责把厂商流变成内部模型事件，再由 `streaming_runtime` 变成第 6 节的前端事件。前端不读厂商原始 SSE。

内部模型事件（不直接出 HTTP）：`message_start`、`text_delta`、`reasoning_delta`、`tool_call_start`、`tool_call_delta`、`tool_call_end`、`usage`、`model_error`、`message_end`。

连接测试与真实运行分开：测试不创建 thread。真实运行把非敏感快照写入 `runs.model_snapshot`。认证失败、地址不可达、模型不存在、不支持工具调用要能区分到 `error.code` 或 `test_detail`，对应产品验收 A09。

限流与超时：运行标 `failed` 或按现有 run_limits 中止，保留已产生事件和文件改动，不自动换档案。

---

## 10. 第一阶段明确没有的接口

| 能力 | 做法 |
|---|---|
| 撤销本轮变更 | `POST /runs/{id}/revert` 返回 501，界面不放按钮 |
| 运行中追加指令 | 无接口 |
| 会话改绑项目 | 无接口 |
| 硬删除项目 / 删用户磁盘 | 无接口 |
| Gitee、schedules、Slack | 删除，不保留兼容；GitHub PR 工具见第 12 节 |
| 登录注册、`/me` 团队字段 | 不作为产品契约 |
| WebSocket 语音 | 不实现；文本继续用 SSE |

越权读写由 Backend 拒绝，经工具事件返回给模型和前端，`error.code` 可用 `project_path_denied` 或工具 `tool_end.status=failed`。第一阶段没有“额外授权目录”的 REST。

---

## 11. 与现有代码的替换清单

| 现有 | 目标 |
|---|---|
| `DashboardThreadMessageRequest.repo` | `project_id` + `client_request_id` |
| `DEFAULT_REPO_URL` / PR payload | 删除 |
| `GET /options`、`GET /me` | `/model-profiles`、`/settings`、`/session` |
| 无 cancel | `POST /runs/{id}/cancel` |
| 无 events cursor | `GET /runs/{id}/events` |
| 断开即丢实时 | `GET /runs/{id}/live` |
| 无 Diff API | `GET /runs/{id}/diff` |
| SSE `done` 兼作成功 | `run_terminal` + `stream_end` |
| 前端 AgentStatus 三态 | 后端七态 |

WP-E / WP-F 对接时以本文为前后端联调契约。字段变更先改本文再改代码。

---

## 12. GitHub 工具与凭据

第一阶段删除 Gitee API、工具、凭据配置、默认仓库、提示词和产品入口，按 GitHub REST 重写三个对应工具。只支持 GitHub.com，不把托管平台作为项目身份，不添加远程 PR 管理页面。

### 12.1 本地凭据接口

全部位于 `/dashboard/api` 下，并要求本地 Bearer：

| 方法 | 路径 | 请求与响应 |
|---|---|---|
| GET | `/github/credential` | `{ "has_token": true, "token_hint": "…abcd" }`；没有则 false/null |
| PUT | `/github/credential` | `{ "token": "…" }`；非空时写 Windows 凭据 `ARH/github`，空值不覆盖；返回同 GET 的掩码状态 |
| DELETE | `/github/credential` | 清除成功或原本不存在均为 204；失败返回脱敏错误，允许重试 |

只在现有设置中放 Token 输入、状态与清除入口；不回读 Token，不新增账号、OAuth 或凭据业务表。未配置不影响本地编码；公开 PR 可以匿名读取，私有资源和写操作需要有效 Token。配置状态不等于拥有目标仓库权限，真实请求遇到认证、权限或限流问题时明确返回，不自动换账号。

### 12.2 Agent 工具契约

| 工具 | 输入 | 结果与边界 |
|---|---|---|
| `get_github_pull_request_context` | `owner`、`repo`、`number` | PR 元信息、提交、变更文件/可用 patch、普通评论；处理分页和总量限制，缺失或截断明确标记 |
| `open_github_pull_request` | `owner`、`repo`、`head`、可选 `base`、`title`、`body` | 返回 PR 编号、URL、是否复用已存在的同 head/base 开放 PR；不自动 commit 或 push |
| `publish_github_pr_comment` | `owner`、`repo`、`number`、`body` | 发布一条 PR 会话普通评论，返回评论 ID 与 URL；不实现逐行 review comment |

仓库参数来源于用户明确目标，或用户要求操作的当前项目 Git remote；无明确目标时询问，不设默认远程仓库、不 clone 到 ARH 内部目录。创建 PR 的 head 必须已经推送；base 缺省时读取目标仓库默认分支，不硬编码 master/main。title/body 由当前任务生成，不能为空或使用教学占位文案。

工具内部复用 `requests` 等现有 HTTP 依赖，固定向 `https://api.github.com` 发请求，不提供携带 Token 请求任意 URL 的通用工具。设置明确超时和取消检查，分页链接也校验来源；不把 Token 传给项目子进程。普通 git 的 SSH/HTTPS 认证仍由用户已有 Git 环境负责。

读工具可提供给主 Agent 和只读 Reviewer。写工具仅提供给主 Agent 的 `sync` 运行，而且必须有用户对当前仓库、操作及 PR（如适用）的明确指令；运行管理器记录本轮授权动作，工具再次核对，不能仅凭 task_kind 或模型自报授权。普通 coding 结束不挂载或调用发布工具。没有独立审批工作台；目标或动作不明确时通过会话询问。

远程写请求发出后超时、断线或被取消，不能保证 GitHub 没有执行。工具事件标记 `result_unknown=true`，不得自动重发写请求或宣称远程撤销成功；继续时先查询远程结果，无法确认再询问。创建 PR 可用同仓库 head/base 查询已有开放 PR；普通评论不提供服务端幂等保证，不凭正文相同就静默合并。

PR 和评论 URL 只作为工具结果与回复展示，不作为运行终态或项目必填字段。不新增一套供界面直接绕过运行管理的 PR 写接口。Issue 管理、Actions、合并 PR 和行级审查发布留待后续明确需求。

实现参考：[GitHub Pull requests REST](https://docs.github.com/en/rest/pulls/pulls)、[普通评论 REST](https://docs.github.com/en/rest/issues/comments)。PR 会话普通评论使用 issue comments 接口，不能照搬 Gitee 路径或返回结构。
