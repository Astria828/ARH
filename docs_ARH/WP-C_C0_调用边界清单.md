# WP-C C0：调用边界清单

> 日期：2026-09-25  
> 核对对象：`ARH_1` 运行时代码里的 Gitee import、旧 `repo_url` 调用、Dashboard 与脚本入口。  
> 结论：新装配已经按 `project_id` / `run_id` 工作，旧任务入口没有接通。C1 至 C5 已完成。GitHub 读取工具已挂到主 Agent 和 Reviewer；写工具仍要等 WP-E 记录本轮授权。WP-C 自身的完成标准已经达到。A29、A30 还要等真实联调，不能凭工具函数或假 HTTP 记成通过。

## 1. 断点

两条路径在 C0 时没有接上：

| 路径 | 入口 | 当时的行为 |
|---|---|---|
| 新装配 | `prepare_project_execution`、`get_agent` | 要求 `project_id` 和 `run_id`。调用方塞入的 `repo_url`、`project_root` 会被丢掉，项目根只来自已登记项目。 |
| 旧运行 | `run_agent_task(repo_url=...)` | 解析 Gitee 地址、克隆或 pull、按 owner/repo 写旧 Store。`_build_agent_for_runtime` 已经拒绝只用仓库地址装配。 |
| Dashboard | `POST /threads/stream-message` 与带 `thread_id` 的同名接口 | 直接返回 501。请求体里的 `repo` 不会启动任务。 |

C1 没有把请求体改成 `project_id` 后声称可以发任务。501 保持到 WP-E 实现新的提交、排队和事件流。

## 2. C0 依赖清单与 C1 处置

### 启动和装配会 import 的 Gitee 代码

| 位置 | C0 时的引用 | C1 |
|---|---|---|
| `agent/tools/gitee_api.py`、`gitee_tools.py` | URL 解析、Token、PR API、三个工具 | 删除 |
| `agent/tools/__init__.py`、`agent/server.py` | 导出并挂到主 Agent 和 Reviewer | 卸下。Reviewer 只保留本地审查工具 |
| `agent/server.py` | `parse_gitee_repo_url`、`ensure_backend_for_thread`、`create_repo_backend` | 删除旧仓库 Backend |
| `agent/core/runtime.py` | `parse_gitee_repo_url`、`run_agent_task`、clone/pull、按仓库写记忆 | 删除这些执行函数 |
| `agent/core/middleware/context_injection.py` | 无项目时回退解析仓库地址 | 只注入 `project_id` 项目上下文 |
| `agent/core/middleware/memory_update.py` | 按 `repo_url` 写 owner/repo 记忆 | 删除。项目记忆仍走 `update_project_memory_from_text` |
| `agent/core/middleware/tool_sanitize.py`、`tool_error.py` | 规范化 Gitee URL，登记三个 Gitee 工具事件 | 去掉 URL 规范化和这三个工具名 |
| `agent/core/streaming_runtime.py`、`web_search.py`、`fetch_url_tools.py`、`repo_memory_update.py` | `gitee_api.mask_token` | 改为 `permissions.mask_secrets`，继续遮住模型密钥和 Git 凭据 |
| `agent/backends/local_shell.py` | 创建 `gitee_askpass`，把 `GITEE_TOKEN` 注入子进程 | 删除 AskPass。旧 Backend 的子进程环境也去掉凭据 |
| `agent/core/repo_memory.py` | 按 owner/repo 建目录和记忆 | 删除。`project_id` 记忆函数保留 |
| `agent/api/dashboard_routes.py` | `DEFAULT_REPO_URL`、`_normalize_dashboard_repo_url`、PR payload、未接线的 SSE 执行函数 | 删除。两个 POST 和 DELETE 仍返回 501 |

### 旧脚本入口

| 脚本 | C0 | C1 |
|---|---|---|
| `scripts/verify_gitee_auth_flow.py`、`verify_gitee_e2e.py` | 真实 Gitee 认证和端到端 | 删除 |
| `scripts/verify_repo_memory.py` | 依赖 Gitee 仓库记忆和 `create_repo_backend` | 删除。项目记忆由 `verify_project_agent.py` 覆盖 |
| `scripts/inspect_deepagents_stream.py` | import `mask_token` | 改为 `mask_secrets` |
| `scripts/verify_plan_response_runtime.py` | 调用 `run_agent_task(repo_url=...)` | 改为检查不带仓库地址的方案判断和用户内容 |
| `scripts/verify_task_intent.py`、`verify_web_search_tool.py` | 要求导出 Gitee 工具 | 改为确认这些名字不再导出 |

### 允许留在运行时代码里的旧字样

这些不是 Gitee import，也不构成默认发布流程：

- `agent/store/config_access.py` 拒绝名为 `gitee_token` 的字段，避免密钥写入业务库。
- `agent/core/migrations.py` 和 Store 用 `repo_url` 列识别旧教学库，拒绝就地升级。
- `agent/core/checkpoint_history.py` 仍能从历史消息里的“Gitee 仓库地址”标记还原用户原文。
- `agent/prompt.py`、三个 Skill、`agent/reviewer_rules/default_review_rules.md` 仍写着克隆、自动提交和 Gitee PR。这是 C2。
- `ui/src` 没有 Gitee 默认输入。教学文档、`docs_ARH` 和历史日志保留。

## 3. C1 之后仍留给后续工作包

- 方案确认、方案修订、从 checkpoint 取可确认方案，以及不带仓库地址的用户内容组装，留在 `agent/core/runtime.py`。它们不是可调用的任务入口。
- `_build_agent_for_runtime` 只接受 `project_id` 和 `run_id`。没有新的 HTTP 提交。
- GitHub 三个工具、假 HTTP 验证、读写工具挂载分别属于 C3、C4。
- Windows 凭据和设置 API 属于 WP-D。运行排队、取消和远程写结果属于 WP-E。

## 4. 验证

2026-09-25 使用仓库 `.venv` 的 Python 3.14，用户目录解释器可以执行。

| 检查 | 结果 |
|---|---|
| `scripts/verify_projects.py` | 9 项通过，0 失败 |
| `scripts/verify_project_api.py` | 通过 |
| `scripts/verify_backend_paths.py` | 通过 |
| `scripts/verify_project_agent.py` | 通过 |
| 导入 `agent.app` 后已加载模块名不含 `gitee` | 通过 |
| 两个旧 POST 入口，请求体仍带 Gitee 仓库地址 | 都返回 501 `not_implemented` |
| `scripts/verify_plan_response_runtime.py` | 通过 |
| `scripts/verify_task_intent.py`、`scripts/verify_web_search_tool.py` | 通过 |

没有把 501 改成可运行的 `project_id` 任务，也没有访问真实 GitHub。

## 5. C2：本地项目语义

2026-09-25 已把模型可见规则改成当前项目：

- 系统提示、Reviewer 提示和三个 Skill 使用 `/project` 与 `/memories/project.md`。本地项目可以没有远程仓库。
- 编码交付是本地修改和真实验证。提示词和 Skill 不要求自动 commit、push 或创建 Pull Request。
- `sync` 只承接用户这轮明确提出的拉取、提交、推送或发布。远程发布工具还没有挂上，提示词要求说明这一点，不编造链接。
- Reviewer 只读本地 diff 或用户指定的 ref。`get_review_diff_summary` 使用本轮 `project_id` 的项目目录，不再打开旧的全局工作区。
- 默认审查规则去掉旧平台和 AskPass。当前 Vue 源码没有 Gitee 默认仓库输入。

仍保留：`config_access.py` 拒绝字段名 `gitee_token`；`checkpoint_history.py` 识别已经落库的旧消息标记。GitHub 协议见第 6 节。

## 6. C3：GitHub REST

2026-10-13 已实现三个工具的协议，并用假 HTTP 验证。没有访问真实 GitHub，也没有挂到 Agent。

- `agent/tools/github_api.py` 固定请求 `https://api.github.com`，带超时、分页来源校验和总量上限。
- 读取 PR 时同时取元信息、提交、变更文件和可用 patch、issue comments。缺失 patch 和截断都单独标记。
- 创建 PR 前按同一 head/base 查询开放 PR，能复用就不再创建。`base` 省略时读取仓库默认分支，不写死 `main` 或 `master`。
- 普通评论走 `/repos/{owner}/{repo}/issues/{number}/comments`。相同正文不会合并，也不发布逐行 review comment。
- 写请求只发一次。超时、断线、空的 5xx 和写请求重定向返回 `github_result_unknown`，不自动重发。创建结果不确定时只再做一次读取查询。
- `agent/tools/github_tools.py` 暴露同名工具。公开读取可以不带 Token。`authorize_github_write` 在运行授权接入前拒绝写操作，且不读取环境变量。
- `agent.tools` 和 `agent/server.py` 都还没有挂这些工具。Windows 凭据属于 WP-D，运行授权和取消属于 WP-E，真实仓库联调属于 WP-G。

```powershell
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_github_tools.py
```

2026-10-13 在本机执行：12 项通过。覆盖匿名读取、错误分类、分页来源和总量截断、缺失 patch、默认分支、已有 PR 复用、校验失败不重发、写请求丢失、评论路径，以及写入口默认不发请求。

## 7. C4：工具可见性与授权位置

2026-10-13 已把读取工具挂进装配，写工具仍不出现。

- `get_github_pull_request_context` 进入主 Agent、Reviewer 和通用子 Agent 的工具列表，并从 `agent.tools` 导出。没有 Token 时匿名读取公开 PR，不读环境变量。
- `recorded_github_write_actions()` 是唯一授权来源。它现在固定返回空集。任务类型和模型自报不能放行。
- 只有这个集合里的动作才会挂到主 Agent，并让对应写工具真正发请求。Reviewer 和通用子 Agent 显式声明自己的工具，不会继承以后挂上的写工具。
- 创建 PR 和发布评论没有放进 `agent.tools.__all__`，`server.py` 也不直接点名它们。
- 提示词和 `code-review` 说明可以按用户给出的 owner、repo、编号读取 PR，但不能创建或评论。

同一条 `scripts/verify_github_tools.py` 在本机再次通过，并覆盖默认工具清单、只授权创建时 Reviewer 仍看不到写工具，以及未记录授权时写调用不发请求。

## 8. C5：回归与交接

2026-10-13 复跑了 WP-B、启动鉴权、Reviewer 和 GitHub 假 HTTP。没有访问真实 GitHub，也没有把 501 改成可运行的任务提交。

| 检查 | 结果 |
|---|---|
| `scripts/verify_projects.py` | 9 项通过，0 项环境限制，0 项失败 |
| `scripts/verify_project_api.py` | 通过。无令牌 401，错误来源 403，项目登记与边界仍按 WP-B |
| `scripts/verify_backend_paths.py` | 通过 |
| `scripts/verify_project_agent.py` | 通过 |
| `scripts/verify_backend.py` | 通过。`/health` 只有 `ok`、`name`、`store_ok`。无令牌 401，错误 Origin 和 `null` Origin 403。两个旧 POST 和 DELETE 在请求体带旧仓库地址时仍返回 501 `not_implemented` |
| `scripts/verify_reviewer_diff.py`、`verify_reviewer_rules.py`、`verify_review_task_kind.py` | 通过。本机没有 `DEEPSEEK_API_KEY` 时意图分类回退关键词，脚本仍通过 |
| `scripts/verify_github_tools.py` | 12 项通过 |
| `scripts/verify_task_intent.py`、`verify_repo_bootstrap_skill.py`、`verify_skills_sync.py`、`verify_plan_response_runtime.py` | 通过。编码提示和 Skill 不要求自动 commit、push 或创建 Pull Request |

`scripts/verify_backend.py` 现在同时清点运行时 Python 和当前前端源码里的 `gitee`、`GITEE`、`msb-goldbin`。导入 `agent.app` 后没有名称含 `gitee` 的模块。`pyproject.toml` 仍使用既有的 `requests`，没有 PyGithub、github3 或 keyring。业务库仍是 schema 版本 1，没有凭据表或仓库表。

源码里只保留两处旧字样：

- `agent/store/config_access.py` 拒绝字段名 `gitee_token`，避免密钥写入业务库。
- `agent/core/checkpoint_history.py` 仍用已经落库的「Gitee 仓库地址：」切出用户原文。

教学文档、`docs_ARH` 和检查脚本里的反例字样保留。已删除四个无法再导入的孤立字节码：`gitee_api`、`gitee_tools`、`verify_gitee_auth_flow`、`verify_gitee_e2e`。

2026-10-13 已删除两份不参与启动的遗留文件：旧静态构建 `ui/dist`，以及带旧工程 askpass 的 `.tmp_fetch_url_workspace`。启动器使用 Vite 源码；`ui/src` 的默认仓库是空字符串，输入区写明旧入口已停用。同日移除了会抛错的 `record_event`、旧 `LocalShellBackend` 和旧 `Workspace`。原先只覆盖这些入口的校验脚本已改到 `RunShellBackend` 和 `event_sink`。`persist_event` 仍留给 WP-E，目前没有调用方。

### 交给后续工作包

这些接口都还没有实现。缺它们时，不把 WP-C 记成产品可用。

| 工作包 | 待接入口 | 当前状态 |
|---|---|---|
| WP-D | `agent/core/credentials.py`，以及 `GET` / `PUT` / `DELETE /dashboard/api/github/credential` | 文件和路由都不存在。Token 以后写入 Windows 凭据 `ARH/github`。`resolve_github_token()` 固定返回 `None`，不读环境变量、命令参数或项目配置。模型创建仍读 `DEEPSEEK_*` |
| WP-E | `recorded_github_write_actions()`，以及 `project_id` 任务提交、取消、重连、本轮 diff | 授权集合固定为空。只有被记下的动作才能挂到主 Agent 并发写请求；`sync` 任务类型本身不能放行。两个 `POST /threads/stream-message` 保持 501。不另做绕过运行管理的 PR 写接口 |
| WP-F | React 工作台和设置里的 Token 入口 | 当前界面仍是 Vue。A26 的整页遍历留在这里 |
| WP-G | 用户指定仓库上的真实 A29、A30 | 匿名协议和假 HTTP 已经通过。读取真实 PR、配置 Token，以及明确授权后的创建和评论，都还没做。`repo-bootstrap-analysis` 的目录名可以留到这时再改 |

A26 在本包的范围是：运行时和当前 Vue 源码没有 Gitee 默认流程。A29、A30 未通过。
