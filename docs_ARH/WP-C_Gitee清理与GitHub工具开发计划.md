# WP-C：清理 Gitee 并接入 GitHub PR 工具开发计划

> 制定日期：2026-09-25  
> 计划性质：基于 `ARH_1` 当前代码和 `docs_ARH` 既有规格的下一工作包实施计划  
> 上位依据：[开发计划书](./02_开发计划书.md)第 7 章、[API 与事件协议](./04_API与事件协议.md)第 12 章、[产品范围与交互规格](./01_产品范围与交互规格.md)的 A26/A29/A30

## 1. 当前基线与判断

WP-B 的 B0–B5 已有实现和验收记录。项目登记、目录选择、虚拟路径隔离、只读命令限制，以及按 `project_id` 和 `run_id` 装配本轮 Backend，均已有对应代码和验证脚本；详见 [WP-B 实现检查清单](./WP-B_B0_实现检查清单.md)。这说明可以进入 WP-C，但不代表用户已能从界面发起新项目任务。

本次代码核对发现：

- `agent/server.py` 的新装配路径已调用 `prepare_project_execution`，但主 Agent 和 Reviewer 仍挂载 Gitee 工具，且保留了旧仓库 Backend 代码。
- `agent/core/runtime.py` 的正式 `run_agent_task` 仍以 `repo_url` 为输入，调用 Gitee 解析、克隆和旧 Store 写入；`_build_agent_for_runtime` 已要求 `project_id/run_id`。两条路径尚未接通。旧 Dashboard POST 入口目前返回 501，不能把它当作可运行的 ARH 任务链。
- `agent/api/dashboard_routes.py` 仍含默认 Gitee 仓库、`repo` 请求体和旧 PR 展示逻辑；`agent/prompt.py`、三个内置 Skill、Reviewer 提示、部分记忆和流事件代码仍引用 Gitee。旧 `LocalShellBackend` 留有 AskPass 与凭据注入代码；新 `RunShellBackend` 已采用隔离后的子进程环境。
- `agent/api/routes.py` 的健康检查目前只返回 `ok/name/store_ok`，已没有 `has_gitee_token`。这项只需回归确认。
- `ARH_2` 在本包只作界面交互参考；不移植它的云端后端、PR 管理页或发布模块。

本次首次在受限命令环境中运行 `.venv/Scripts/python.exe` 时，因该虚拟环境需要启动位于用户目录的基础解释器而被拒绝访问（退出码 101）。在受限环境外只读复核时，虚拟环境和基础解释器均正常显示 Python 3.14.2；WP-B 的 `verify_projects.py`（9 项通过）、`verify_project_api.py`、`verify_backend_paths.py`、`verify_project_agent.py` 四项检查均通过。因此这是本次工具执行权限的限制，不是项目 Python 环境损坏。

## 2. 本包目标与边界

1. 从运行时代码、当前前端源码和用户可见文案中清除 Gitee 默认流程、凭据注入、自动提交/推送/建 PR 规则；保留普通本地 Git 使用能力。
2. 按 GitHub.com REST 实现三个工具：`get_github_pull_request_context`、`open_github_pull_request`、`publish_github_pr_comment`。本地项目始终由 `project_id` 定位；远程仓库仅来自用户明确目标或该项目的 Git remote。
3. 本包完成工具协议、装配边界和假 HTTP 验证。Windows 凭据 `ARH/github` 的设置接口和共用凭据模块由 WP-D 接入；运行级明确授权、取消、事件结果由 WP-E 接入；真实远程联调和第一阶段整体验收由 WP-G 完成。在这些依赖到位前，远程写工具不能成为可执行入口。
4. 保留现有 `_1` Reviewer 链路，改为读取本地差异或指定 GitHub PR；Reviewer 不发布评论。普通 coding 不自动 commit、push 或发布。只有获得明确授权的 sync 运行，未来才能挂载写工具。

本包不新增 GitHub SDK、OAuth、账号或仓库表、独立 PR 页面、远程仓库克隆工作流，也不重做 WP-E 的 Run Manager 或 WP-F 的 React 工作台。

## 3. 实施顺序

| 步骤 | 工作内容 | 结束门槛 |
|---|---|---|
| C0：冻结调用边界 | 逐项列出 Gitee import、旧 `repo_url` 调用、旧 Dashboard/脚本入口；确认新 `project_id/run_id` 装配与旧运行入口之间的断点。验证脚本在允许执行用户目录解释器的环境中运行。 | 有可复验的依赖清单；WP-B 四项检查能运行或记录明确的环境阻塞。 |
| C1：移除旧运行链 | 删除 Gitee API、工具、AskPass、默认仓库、旧 clone/pull 与自动 PR 收尾，以及只服务旧链路的 helpers。清理 `runtime.py` 中不能按新 Store 工作的 Gitee 路径；保留 WP-E 需要的纯任务判断/方案逻辑时，应使其不再依赖仓库 URL。 | 启动和 Agent 装配不 import Gitee；旧 POST 入口继续明确返回 501，直到 WP-E 实现新任务接收。不得把请求体换成 `project_id` 后就声称可运行。 |
| C2：统一本地项目语义 | 更新系统提示、Reviewer 提示、三个 Skill、审查规则、上下文注入和记忆代码：项目根用 `/project`，项目记忆按 `project_id`；编码交付为本地变更和真实验证；远程发布须明确授权。清除旧 Vue 中的 Gitee 默认输入/提示，不在本包建设新界面。 | 本地项目可不关联远程仓库；只读 Reviewer 不写项目或发布；源码没有旧平台默认行为。 |
| C3：实现 GitHub REST | 沿用 `agent/tools` 现有 API/工具分层和 `requests` 依赖。固定 `https://api.github.com`，加超时、来源校验、分页与总量上限。读取 PR 元信息、commits、files/patch、issue comments；建 PR 前查同 head/base 开放 PR，base 缺省时查仓库默认分支；评论走 issue comments。 | 假 HTTP 验证正确路径、分页、截断/缺失、默认分支、已有 PR 复用、错误分类和远程结果不确定；不访问真实 GitHub 写接口。 |
| C4：接入工具可见性与授权接口 | 读取工具可挂给主 Agent 和只读 Reviewer。写工具只保留供 WP-E 接入的明确授权校验位置；WP-E 未提供服务端记录的本轮授权时不挂载写工具。Token 由 WP-D 的共用凭据层提供，暂不从 `.env`、命令参数或项目子进程环境读取。 | 普通 coding 与 Reviewer 的工具列表中没有写工具；无 Token 仍可做本地任务和公开 PR 匿名读取；写入口在依赖未完成时不可执行。 |
| C5：回归与交接 | 运行 WP-B 回归、启动/鉴权检查、Reviewer 与 GitHub 假 HTTP 检查；逐项清点运行时代码及当前前端源码中的 Gitee 引用。记录 WP-D/E/G 接口待办。 | 达到第 5 节的本包完成标准；未联调事项不标为 A29/A30 完全通过。 |

C1 和 C2 可以按文件交错实施，但每次删除旧模块后立即检查 import 链，避免旧 Dashboard 或中间件在启动时引用已删除文件。C3 的低层 HTTP 能力可独立开发；C4 必须在 C1/C2 的工具暴露边界清晰后接入。

## 4. 预计修改范围

| 范围 | 预计处理 |
|---|---|
| `agent/tools/gitee_api.py`、`gitee_tools.py` | 删除；新增同层 `github_api.py`、`github_tools.py`，复用现有 `requests`。 |
| `agent/tools/__init__.py`、`agent/server.py` | 去掉旧导出和旧仓库 Backend；主 Agent/Reviewer 分别挂允许的读工具，写工具等待 WP-E 的运行授权。 |
| `agent/core/runtime.py`、`agent/api/dashboard_routes.py` | 清除旧 `repo_url` 执行链和默认仓库；维持禁用的旧提交入口，具体 `project_id` 提交/SSE 由 WP-E 实现。 |
| `agent/backends/local_shell.py`、`agent/core/streaming_runtime.py`、`agent/core/middleware/context_injection.py` | 删除 AskPass 和 Gitee import；脱敏继续保护模型/GitHub 凭据，不能因为删旧模块而失去通用脱敏。保留 WP-B 新的运行 Backend。 |
| `agent/core/repo_memory.py`、`repo_memory_update.py` | 删除按 Gitee owner/repo 建项目和记忆的旧分支；沿用现有按 `project_id` 的记忆函数。 |
| `agent/prompt.py`、`agent/skills/`、`agent/reviewer_rules/`、`agent/core/task_intent.py` | 纠正本地项目、只读审查、sync 和发布语义；完整交互打磨仍归 WP-G。 |
| `agent/api/routes.py`、`ui/src/` | 前者只做健康检查回归；后者清理遗留 Gitee 默认值和文案。React 迁入由 WP-F 完成。 |
| `scripts/` | 删除 Gitee e2e/认证脚本及过期 import；新增 `verify_github_tools.py`。修订直接依赖旧仓库任务入口的检查脚本，不保留会失败的旧验证入口。 |

只改有真实调用或用户可见影响的文件。历史教学文档、旧数据库和 `ARH_2` 保留作参考，不做全仓库文本替换。

## 5. 验证与完成标准

### 自动检查

- 启动后 `/health`、本地 Bearer/Origin 校验及 WP-B 项目 API、目录边界、项目装配检查保持通过。
- 假 HTTP 覆盖：公开 PR 无 Token 读取、私有/权限/限流/404、分页 Link 来源校验、列表截断、缺失 patch、默认分支、同 head/base 开放 PR 复用、普通评论路径、请求超时及响应丢失后的 `result_unknown`。写请求绝不自动重发；评论不凭相同正文自动去重。
- 检查普通 coding 和 Reviewer 的工具清单，确保没有发布工具；编码提示和 Skill 不要求自动 commit/push/PR。
- 扫描运行时 Python 和当前前端源码中的 `gitee`、`GITEE`、`msb-goldbin`，区分必须清除的运行时代码与允许保留的历史文档/教学数据；没有新的业务表或依赖。

### 阶段验收口径

- **WP-C 自身完成**：旧平台运行链已清除，新 GitHub 三工具通过隔离的协议验证，读写工具的挂载边界正确，应用可启动，WP-B 回归通过。
- **仍待后续工作包**：WP-D 提供 Windows 凭据与设置 API；WP-E 提供新任务提交、服务端授权、取消和远程写结果事件；WP-F 展示设置与运行结果；WP-G 在用户指定的仓库做明确授权下的真实 A29/A30 联调。缺少这些依赖时，不把“工具函数存在”记成产品可用或 A29/A30 完成。
- A26 的本包部分是运行时与当前界面无 Gitee 默认流程；第一阶段全页面验收仍在 WP-F/G。

## 6. 主要风险与处理

| 风险 | 处理 |
|---|---|
| 删除 `gitee_api.py` 后旧中间件、流事件、记忆或脚本仍 import 它 | C0 建引用清单；按调用链删除或改到已有项目路径；每批修改后做启动/import 检查。 |
| 为了“先跑通”而重新启用旧 Dashboard POST | 保持 501；WP-E 依据新 API、Store 和调度契约实现真正提交，避免向新库写旧 `repo_url` 数据。 |
| PR 创建或评论请求已到 GitHub，但客户端收不到响应 | 返回并保存结果不确定语义；不自动重发。PR 可查询相同 head/base；评论需人工或后续查询确认。 |
| GitHub Token 泄露到日志、模型、文件或项目子进程 | 凭据仅由 WP-D 共用层取用；HTTP 错误及事件脱敏；复用 WP-B 的子进程环境清理。 |
| 将 WP-C 的假 HTTP 通过误当成真实产品闭环 | 分开记录工具协议通过与 WP-D/E/F/G 依赖，最终 A29/A30 按实际运行和显式授权验收。 |

