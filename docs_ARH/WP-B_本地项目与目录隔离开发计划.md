# WP-B：本地项目与目录隔离开发计划

> 文档性质：基于当前代码与 ARH 产品、数据模型、API 规格拆解的实施计划。本文描述待实施工作，不代表下列能力已经交付。
>
> 上位规格：[产品范围与交互规格](./01_产品范围与交互规格.md)、[数据模型与迁移设计](./03_数据模型与迁移设计.md)、[API 与事件协议](./04_API与事件协议.md)、[开发计划书 WP-B](./02_开发计划书.md#6-第一阶段-wp-b本地项目与目录隔离)。若本文与这些规格冲突，以规格文档为准。

## 1. 当前基线

WP-A 的业务数据基础已经进入代码：`projects` 表和路径唯一索引已存在；`agent/store/config_access.py` 已包含项目新增、查询、改名、重新绑定、归档、恢复及项目忙碌检查等数据访问操作；`verify_store_schema.py` 已覆盖相应 Store 行为。

B0 至 B5 已进入代码。执行态 Agent 由 `project_id`、`run_id` 和 `task_kind` 装配本轮 Backend，不再用仓库地址选择项目根。项目侧栏、发任务排队和 Gitee 清理分别仍属 WP-F、WP-E、WP-C。

## 2. 交付目标与边界

交付后，后端能登记已有本地目录或新建空目录，并通过稳定 `project_id` 管理项目；每轮 Agent 的项目根目录由后端查询并绑定，模型不能自行指定项目根；文件工具和命令工作目录遵循当前项目边界；ARH 的计划、记忆、临时产物、日志、Skill 和凭据不写入用户项目。

本 WP 包含项目路径校验、项目生命周期 API、Windows 文件夹选择、Backend 虚拟路径映射和 Agent 项目身份接入。前端项目侧栏和表单由 WP-F 完成；运行排队、取消、重连、继续和本轮 Diff 由 WP-E 完成；Gitee 全量清理及 GitHub 工具由 WP-C 完成。

首期权限是应用层约束。可写项目命令仍以当前 Windows 用户权限执行，项目脚本可能访问项目目录以外的文件；不把 Backend 路径检查描述为操作系统沙箱，也不在 WP-B 新增系统级沙箱或逐命令审批流程。

## 3. 实施阶段与合入顺序

| 阶段 | 交付内容 | 主要文件 | 完成门槛 |
|---|---|---|---|
| B0：WP-A 接口核对与契约冻结 | 复用现有 Store 操作，列出路径与项目状态规则 | `agent/store/config_access.py`、`agent/store/schema.sql`、`docs_ARH/04_API与事件协议.md` | 明确哪些规则由领域层负责，Store 不重复实现路径解析 |
| B1：项目路径领域逻辑 | 路径规范化、真实路径比较、重复/重叠和内部目录拒绝 | 新增 `agent/core/projects.py`、`scripts/verify_projects.py` | 路径规则测试通过，项目数据尚不经 HTTP 修改 |
| B2：项目管理 API 与目录选择 | 登记、新建、查询、改名、重新绑定、归档/恢复和文件夹选择 | 新增 `agent/api/project_routes.py`；修改 `agent/api/__init__.py`、`agent/app.py` | API 契约、状态码和 Store 状态一致；所有业务请求继续受本地令牌保护 |
| B3：Backend 多根虚拟路径与权限 | 将 `/project`、`/artifacts`、`/reviews`、`/temp`、`/skills`、`/memories` 映射到对应位置 | 修改 `agent/backends/workspace.py`、`agent/backends/local_shell.py`、`agent/backends/permissions.py`；新增 `scripts/verify_backend_paths.py` | 越界、链接逃逸和只读命令测试通过；项目内无 ARH 运行数据 |
| B4：Agent 按项目装配 | runtime/get_agent 接收 `project_id`，上下文、记忆和命令 cwd 绑定当前项目 | 修改 `agent/server.py`、`agent/core/runtime.py`、`agent/core/repo_memory.py`、`agent/core/repo_memory_update.py`、`agent/core/middleware/context_injection.py`、`agent/tools/runtime_context.py` | 不再从仓库 URL 推导本地项目路径；不同项目的路径和记忆隔离 |
| B5：WP-B 验收与交接 | 对照 A03–A07 的后端验收场景，整理未覆盖项并交接依赖 | `scripts/verify_projects.py`、`scripts/verify_backend_paths.py`、开发计划及验收记录 | 后端项目管理与路径隔离门槛通过，可进入 WP-C/WP-D/WP-E/WP-F 对接 |

阶段顺序有依赖：B1 先定义唯一的路径判定规则，B2 调用该规则后写 Store；B3 以该规则作为 Backend 最终边界；B4 才把 `project_id` 接入 Agent 装配。B0 可与文档核查并行，B5 在 B1–B4 完成后执行。

## 4. 分阶段实施内容

### B0：WP-A 接口核对与契约冻结

先确认 `projects` 表字段、归档项目的 `root_path_key` 唯一约束、Store 的活动运行检查及错误类型与数据模型文档一致。复用 `LocalSqliteStore` 上的项目 CRUD，不把 Windows 文件系统访问或符号链接判断塞进 Store。

核对项目 API 的对象字段和错误语义，以 API 文档第 3 节为准。项目状态只有 `active` 与 `archived`；归档保留项目 ID、会话和磁盘目录；重新绑定保留项目身份；WP-B 不提供硬删除项目接口。

**阶段产物：**一份实现检查清单，记录现有 Store 已覆盖的场景和 API/路径层需要补齐的场景。若 WP-A 字段与文档不一致，先修订对应规格或迁移，再进入 B1。

### B1：项目路径领域逻辑

新增 `agent/core/projects.py`，集中提供路径规范化、目录可用性检查、真实路径键生成、内部目录拒绝、项目重叠检查，以及登记/新建/重新绑定前可复用的验证入口。项目 API 和 Backend 不各自实现一套比较规则。

校验需要覆盖：

- Windows 绝对路径、不同盘符、大小写、尾部分隔符、中文和空格。
- `..`、绝对路径绕过、符号链接和 junction；以最终解析路径判断是否仍位于授权根内。
- 已存在路径确为可访问目录；新建项目目标不存在，父目录存在且可写；新建名称只能是单层文件夹名。
- 同一真实目录不能重复登记；归档项目占用的路径仍指向原项目。
- 活动和归档项目之间均不允许根目录互相包含。
- ARH 程序目录和 `ARH_DATA_DIR` 与候选项目不能相同或互相包含。

路径比较应使用规范化后的最终文件系统位置生成 `root_path_key`，再由现有唯一索引处理并发重复写入；不能只依赖字符串大小写转换。对于尚不存在的新建目标，按已存在父目录的真实路径加单层名称生成候选路径，并在创建后再次确认最终位置符合策略。

**验证重点：**临时目录测试路径规范化、符号链接/junction、同一路径不同表示、双向重叠、内部目录和缺失/无权访问路径。平台不支持创建某类链接时，应将该项标为环境限制，不能把未执行报告为通过。

### B2：项目管理 API 与 Windows 文件夹选择

新增 `agent/api/project_routes.py` 并注册到现有 Dashboard API。业务接口继续经 `LocalAccessMiddleware` 校验 Bearer、Host 与 Origin。路由调用 B1 领域逻辑，再调用 WP-A Store；项目响应里的 `path_accessible` 是查询时探测结果，不持久化为项目状态。

实现 API 文档规定的操作：

- `GET /projects?status=active|archived|all` 与 `GET /projects/{project_id}`。
- `POST /projects`：登记已有目录，或创建并登记空目录。已存在目标返回冲突并引导登记；若目录创建成功但 Store 写入失败，返回真实路径，保留该目录，不自动删除。
- `PATCH /projects/{project_id}`：只改显示名称及项目默认模型引用，不重命名磁盘目录。
- `POST /projects/{project_id}/relink`：仅在没有活动运行时重新绑定有效目录；保持 `project_id` 与历史会话不变。
- `POST /projects/{project_id}/archive` 与 `/restore`：归档有活动运行时拒绝；恢复时重新校验路径，不在旧位置自动创建目录。
- `POST /projects/browse`：在 Windows 后端打开原生文件夹选择窗口，区分 `existing` 与 `parent`；用户取消返回 `cancelled: true`，不创建记录也不作为错误。

对数据库中的重复路径竞态，需要将唯一索引冲突转换成 API 文档定义的 `409 project_path_duplicate`，并提供既有项目 ID 和 active/archived 状态。路径不存在、不是目录或无权访问返回路径校验错误；重叠和内部目录返回对应 `422`。不要在响应或日志中回显密钥或凭据内容。

**验证重点：**用临时 ARH 数据目录和临时项目目录走 HTTP/API 流程，验证鉴权、状态码、重复/归档路径、创建失败语义、活动运行冲突和取消文件夹选择。浏览器文件选择仅验证返回路径，不在此阶段建设前端表单。

### B3：Backend 多根虚拟路径与权限

将当前 `Workspace(root)` 单一根路径改为按每轮运行提供映射的 Backend。虚拟路径映射按架构与 WP-B 规格保持稳定：

| 虚拟路径 | 实际位置 | 访问要求 |
|---|---|---|
| `/project` | 当前项目 `root_path` | 根据本轮 task kind 只读或可写 |
| `/artifacts`、`/reviews`、`/temp` | `ARH_DATA_DIR` 下当前 run 专属目录 | 不写入用户项目；按实际工具用途开放 |
| `/skills` | 程序资源中的内置 Skill 目录 | 默认只读 |
| `/memories` | StoreBackend | 按 `project_id` 隔离，不映射成项目内文件 |

Backend 的路径解析是文件工具最终边界。对虚拟路径和绝对路径都先解析实际目标，再检查其仍处于对应授权根内；处理 `..`、符号链接、junction，以及新文件写入时最近存在父目录指向授权根外的情况。`context_injection` 或工具中间件可以提供更清楚的拒绝信息，但不能代替 Backend 校验。

按 task kind 收紧工具权限：只读任务仅提供文件读取/搜索、固定参数的只读 Git 查询及已启用的远程读取工具，不开放任意 `execute`；可写任务允许必要项目命令。命令 `cwd` 固定为当前项目根，子进程环境不得包含模型密钥或 GitHub/Gitee 凭据。WP-B 可移除运行链路对 Gitee askpass 的依赖；Gitee 文件和遗留工具的全面删除归 WP-C 清理，避免两个工作包重复改动同一功能。

**验证重点：**读写边界、相对路径和绝对路径越界、链接/junction 逃逸、ARH 内部目录写入拒绝、Skill 只读、跨项目 artifacts/memories 隔离、只读任务无法执行命令、子进程 cwd 和 env。可写命令执行的系统权限限制必须如实记录为产品边界。

### B4：Agent 按项目装配

调整 Agent 工厂和 runtime，使其以已验证的 `project_id` 获得项目对象和当前规范化根目录。`project_id` 由经过认证的服务端请求上下文传入；Agent 工具参数不能覆盖项目 ID、根目录或 Backend 根。

将项目身份贯穿本轮上下文：

- `get_agent` 根据当前项目、task kind、运行 ID 创建本轮 Backend 和权限配置，不复用残留其他项目状态的全局 Backend。
- runtime 的项目输入改为 `project_id`，执行前重新检查项目 active 状态和路径可访问性。
- `execute` 的工作目录是当前项目根；只读/可写工具集合与 task kind 一致。
- 项目长期记忆的命名空间和更新入口按 `project_id` 隔离；上下文明确告知虚拟路径 `/project`、当前项目名称及权限模式。记忆格式暂时复用现有仓库记忆的固定章节：`基本信息`、`技术栈`、`启动命令`、`测试命令`、`关键文件`、`已知约定`、`最近结论`；只把仓库身份字段改为项目名称、`project_id` 和虚拟路径，不在 WP-B 新增模板版本或迁移旧记忆正文。
- 删除本地项目选择对 `repo_url`、`repo_owner`、`repo_name` 的依赖。WP-C 再完成 Gitee 模块、提示词、配置和测试文件的全面清理并替换 GitHub 工具。

本阶段只完成项目身份到 Agent 装配的后端内部链路和可重复的验证入口。正式运行接受、排队与用户可见会话闭环须等 WP-E 接入，不在 WP-B 里提前实现第二套 Run Manager。

### B5：WP-B 验收与交接

新增或整理两组聚焦验证：`verify_projects.py` 检查路径策略和项目生命周期；`verify_backend_paths.py` 检查虚拟路径解析及工具权限。已有 `verify_store_schema.py` 继续负责 Store 层，不复制其 CRUD 用例。

对照 A03–A07 中属于后端的验收场景：

| 验收 | WP-B 后端通过条件 |
|---|---|
| A03 | 可登记含中文、空格和另一盘符的本地目录；只写项目元数据，不移动或修改目录内容 |
| A04 | 同一真实目录只对应一个项目；相互包含的目录被拒绝；归档项目不能被重复登记绕过 |
| A05 | 可创建空目录且保持为空；已有目标不覆盖；创建后登记失败时报告路径并保留目录 |
| A06 | 改名不改磁盘名称；重新绑定保持项目身份和会话；活动运行期间拒绝重新绑定 |
| A07 | 移除只归档，保留历史和磁盘文件；恢复时重新校验路径，路径无效时保持归档 |

此外，路径逃逸测试必须覆盖 `..`、绝对路径、符号链接和 junction；只读运行不得通过 Backend 获得任意命令执行能力。每个场景记录实际检查命令或手工步骤及结果；依赖特定 Windows 权限或文件系统的场景注明环境条件。

WP-B 完成后，WP-C 可继续清理旧 Gitee/重写 GitHub 能力；WP-D 接入模型档案；WP-E 将项目 API、项目级运行上下文和忙碌状态纳入统一运行管理；WP-F 再连接项目侧栏、添加项目表单和路径失效状态。前端不得绕过项目 API 自行判断路径安全。

## 5. 文件变更范围

| 动作 | 路径 | WP-B 责任 |
|---|---|---|
| 新增 | `agent/core/projects.py` | 路径规范化、目录规则、重叠与内部路径校验 |
| 新增 | `agent/core/folder_picker.py` | Windows 原生文件夹选择和取消结果 |
| 新增 | `agent/api/project_routes.py` | 项目 HTTP 接口和错误映射 |
| 修改 | `agent/api/__init__.py`、`agent/app.py` | 路由注册 |
| 修改 | `agent/backends/workspace.py`、`agent/backends/local_shell.py`、`agent/backends/permissions.py` | 多根映射、cwd、路径最终校验和按任务类型权限 |
| 修改 | `agent/server.py`、`agent/core/runtime.py` | 按 `project_id` 装配 Agent；旧仓库身份不再决定本地项目根 |
| 修改 | `agent/core/repo_memory.py`、`agent/core/repo_memory_update.py`、`agent/core/middleware/context_injection.py`、`agent/tools/runtime_context.py` | 项目身份、记忆和上下文绑定 |
| 新增 | `scripts/verify_projects.py`、`scripts/verify_backend_paths.py` | 项目路径规则及 Backend 边界验证 |
| 复用 | `agent/store/config_access.py`、`agent/store/schema.sql`、`scripts/verify_store_schema.py` | 复用已实现的数据结构、Store 行为和现有测试 |

本表是预期触及范围，不要求为同一职责额外新增 service、wrapper 或通用权限框架。实施中若发现必须超出此范围，应先确认与 WP-C/WP-E 的归属，避免重复实现运行状态或远程 Git 功能。

## 6. WP-B 完成定义

1. 项目管理 API 与数据模型/API 文档一致，并经本地令牌保护。
2. 已有目录可登记，新建目录保持为空；项目名称、路径重新绑定、归档/恢复遵循既定状态规则。
3. 重复、重叠、程序目录、数据目录及链接逃逸由统一领域策略拒绝。
4. Backend 可把 `/project` 映射到当前项目，并把 ARH 内部资源放入 `ARH_DATA_DIR`，用户项目不出现 ARH 记忆、日志、凭据和运行内部文件。
5. 文件工具最终路径检查有效；只读任务不能获得任意命令执行能力；模型密钥不进入项目子进程环境。
6. Agent 的项目身份以 `project_id` 贯穿后端装配和记忆命名空间，不依赖远程仓库地址。
7. A03–A07 的后端验收记录完成；无失败项被误记为通过，未覆盖平台能力单独说明。

项目侧栏、真实任务发送/运行恢复闭环不作为 WP-B 通过条件，分别由 WP-F 与 WP-E 承接。
