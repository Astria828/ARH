# ARH

Windows 单机、通过本地浏览器使用的 AI Coding Agent。ARH 的 React 工作台已接通项目与模型管理、会话、任务提交、排队、取消、历史恢复、继续运行和本轮 Diff。

产品规格与开发计划见 `docs_ARH/`。
第一阶段的自动检查和待复验项目见 [第一阶段验收记录](docs_ARH/第一阶段验收记录.md)。

当前项目使用 DeepAgents 0.6 系列。0.7 对命令执行 Backend 与文件权限的组合有不同限制，待迁移后再升级。重建虚拟环境时从项目根目录执行 `python -m pip install -e .`。

## 启动

日常入口：

```text
start.cmd
```

首次安装或前端依赖变化后，在项目根目录执行 `npm --prefix ui ci`。

启动器会：

1. 检查 Python 虚拟环境和前端依赖
2. 启动只监听 `127.0.0.1` 的后端（单实例、单 worker、不启用 reload）
3. 健康检查通过后打开 `http://127.0.0.1:3000/`，令牌放在 URL fragment 中，不会打印完整带令牌地址
4. 按 Ctrl+C 只停止本次启动器创建的后端和 Vite

已有实例且令牌校验成功时，启动器只重新打开界面，不另起后端，也不结束未知进程。

开发时也可以：

```powershell
scripts\start_backend.cmd
scripts\start_ui.cmd
```

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `ARH_DATA_DIR` | `%LOCALAPPDATA%\ARH` | 用户数据根目录 |
| `ARH_LOG_DIR` | `%LOCALAPPDATA%\ARH\logs` | 日志目录 |
| `ARH_HOST` | `127.0.0.1` | 只允许回环地址 |
| `ARH_PORT` | `2024` | 后端端口 |
| `ARH_UI_PORT` | `3000` | 开发界面端口 |
| `ARH_LOG_LEVEL` | `INFO` | 日志级别 |

可选在项目根目录放置 `.env`。启动器、前端代理和后端由同一份配置派生端口与数据目录。已经存在于进程中的非空环境变量不会被 `.env` 覆盖。

不再使用 `LX_AICODING_*`、`AI_WORKSPACE_ROOT` 作为正式配置。程序仓库内的 `data/` 是历史教学库，运行时忽略，也不会自动迁移。

## 数据目录

```text
%LOCALAPPDATA%\ARH\
  data\          store.sqlite / checkpoints.sqlite / langgraph_store.sqlite
  logs\          backend.log / agent-runs.log
  runtime\       session-token 与启动器 PID
  cache\
  temp\
```

## 健康检查与身份

```text
GET  /health                         无需令牌，不返回用户目录
GET  /dashboard/api/session          需要 Authorization: Bearer <token>
```

其它 `/dashboard/api/**` 都需要 Bearer，并校验 Host / Origin。

模型档案使用 `/dashboard/api/model-profiles`，全局默认使用 `/dashboard/api/settings`，可选的 GitHub Token 使用 `/dashboard/api/github/credential`。API Key 和 Token 保存在当前 Windows 用户的凭据管理器。创建档案时可省略 Key，以连接无鉴权的兼容服务。保存后可调用档案的 `/test`，以合成请求验证普通文本、流式文本和流式工具调用。已有档案可以重新测试。

本地项目任务由 `POST /dashboard/api/threads/stream-message` 接受，首条消息需要 `project_id` 和 `client_request_id`。运行事件、继续任务、取消与 Diff 接口见 [API 与事件协议](docs_ARH/04_API与事件协议.md)。

## 验证

自动检查使用模拟模型服务，不需要付费 API：

```powershell
npm --prefix ui run build
.venv\Scripts\python.exe scripts\verify_backend.py
.venv\Scripts\python.exe scripts\verify_model_profiles.py
.venv\Scripts\python.exe scripts\verify_credentials.py
.venv\Scripts\python.exe scripts\verify_run_workflow.py
.venv\Scripts\python.exe scripts\verify_run_agent.py
.venv\Scripts\python.exe scripts\verify_run_cancel.py
.venv\Scripts\python.exe scripts\verify_change_set.py
```

模型档案脚本使用模拟 HTTP 和模拟凭据。凭据脚本在当前 Windows 用户下创建、读取、更新并清理一条临时测试凭据。
