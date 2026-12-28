# WP-B B0：实现检查清单

> 日期：2026-09-24  
> 核对对象：`ARH_1` 的 WP-A Store 与 [数据模型](./03_数据模型与迁移设计.md) 第 4.4 节、[API 协议](./04_API与事件协议.md) 第 3 节。  
> 结论：项目表字段、状态和唯一约束与文档一致，不需要先改 schema 或规格。路径解析留在领域层。B1 已按本清单实现。

## 1. 当前项目状态

日常开发以 `D:\X_X\AI coding\ARH\ARH_1` 为准。`ARH_2` 只保留 React 界面作参考，其中没有 WP-A 的项目表。

| 范围 | 状态 |
|---|---|
| 第零阶段启动、本地令牌、独立数据目录 | 已在 `ARH_1` |
| WP-A `projects` 表与 Store CRUD | 已在 `ARH_1`，`scripts/verify_store_schema.py` 通过 |
| 项目领域路径规则 | B1，见 `agent/core/projects.py` |
| 项目 HTTP API、文件夹选择 | B2，见 `agent/api/project_routes.py`、`agent/core/folder_picker.py` |
| Backend 多根虚拟路径 | B3，见 `agent/backends/workspace.py`、`local_shell.py`、`permissions.py` |
| 按 `project_id` 装配 Agent | B4，见 `agent/server.py` 的 `prepare_project_execution` |

`agent/store/config_access.py` 的 `ConfigAccessMixin` 写明路径规范化不在 Store。Store 没有项目硬删除方法。

## 2. 字段核对

`schema.sql` 的 `projects` 与数据模型第 4.4 节一致：

| 列 | 约束 |
|---|---|
| `project_id` | TEXT 主键 |
| `name` | TEXT NOT NULL |
| `root_path` | TEXT NOT NULL |
| `root_path_key` | TEXT NOT NULL |
| `status` | `active` / `archived` |
| `default_model_profile_id` | 可空，外键 `ON DELETE SET NULL` |
| `created_at` / `updated_at` | TEXT NOT NULL，UTC ISO-8601 |
| `archived_at` | 可空 |

`idx_projects_root_path_key` 建在全部项目行上，归档记录继续占用路径。SQLite 的 UNIQUE 使用二进制比较，大小写不同的字符串不会互相冲突。因此 `root_path_key` 必须在写入前已经是最终路径的 casefold，Store 不再做一次大小写或符号链接解析。

API 项目对象不返回 `root_path_key`。`path_accessible` 只在查询时计算，不入库。

## 3. Store 已经覆盖

这些行为由 `LocalSqliteStore` 完成，并用 `verify_store_schema.py` 覆盖：

- 插入时按 `root_path_key` 查重。冲突为 `project_path_duplicate`，`details` 含 `project_id` 与 `status`。归档项目同样返回该冲突。
- `update_project` 只改显示名和默认模型，不改路径。
- `relink_project` 只改 `root_path` 与 `root_path_key`，保留 `project_id`。
- `archive_project` 把状态改为 `archived` 并写入 `archived_at`。已经归档时直接返回，不删会话、不删磁盘。
- `restore_project` 把状态改回 `active` 并清空 `archived_at`。它不检查目录是否存在。
- 活动运行是 `queued`、`running`、`cancelling`。有活动运行时归档和重新绑定抛出 `project_busy`。
- `list_projects(status=active|archived|all)`。
- 模型档案删除时，项目默认模型按外键置空。

Store 接受调用方给出的路径字符串。它不判断目录是否存在、是否重叠、是否落在程序目录或数据目录内。

## 4. 领域层与后续 API 负责

| 规则 | 负责层 | B1 入口 |
|---|---|---|
| 绝对路径、最终位置、大小写、尾部分隔符、8.3 短名 | 领域层 | `resolve_existing_directory` |
| `..`、绝对路径、符号链接、junction 是否仍在授权根内 | 领域层 | `resolve_within_root` |
| 已有目录可访问、确为目录 | 领域层 | `prepare_register` / `prepare_relink` / `prepare_restore` |
| 新建目标不存在，父目录存在且可写，名称只有一层 | 领域层 | `prepare_create` / `create_empty_project_directory` |
| 同一最终目录不能再登记；归档项目仍占用该目录 | 领域层先判断，Store 唯一索引兜底并发 | `prepare_register` |
| 活动项目与归档项目的根目录不能互相包含 | 领域层 | 上述 prepare 函数，调用方传入两种状态 |
| 程序目录与 `ARH_DATA_DIR` 不能与候选项目相同或互相包含 | 领域层 | `PathPolicy.from_settings()` |
| 查询时的 `path_accessible` | 领域层计算，API 放进响应 | `probe_path_accessible` |
| 活动运行拒绝归档和重新绑定 | Store | B2 调用现有 `archive_project` / `relink_project` |
| 恢复时路径无效则保持归档，不创建目录 | 领域层先校验，通过后才调用 `restore_project` | `prepare_restore` |
| Bearer、Host、Origin | 现有 `LocalAccessMiddleware` | B2 注册路由时沿用 |
| Windows 文件夹选择 | B2 `folder_picker` | 本阶段没有 |

调用方把活动项目和归档项目都传给 prepare 函数。重新绑定和恢复用 `project_id` 跳过当前项目自身。

`root_path` 保存 realpath 之后的展示路径：反斜杠、文件系统给出的大小写、去掉 `\\?\` 前缀，盘符根目录保留结尾分隔符。`root_path_key` 是该展示路径的 `casefold()`。符号链接和 junction 登记为目标目录，不登记链接路径本身。

新建目录先取已存在父目录的最终路径，再追加单层名称。`create_empty_project_directory` 创建后再次解析。确认失败时保留目录，不自动删除。

文件工具的边界使用 `resolve_within_root`。它与当前 Python 在 Windows 上的 `os.path.realpath` 一致：先按 Win32 规则折叠 `.` 和 `..`，再解析链接和尚未创建的末尾。最终位置离开授权根则拒绝。只对字符串做大小写转换不能发现链接目标。

## 5. 冻结的错误码

领域层抛出 `ProjectPathError`。B2 按下面的状态码映射，响应沿用 API 文档的 `error.code` / `message` / `details`。

| code | HTTP | 场景 |
|---|---|---|
| `invalid_request` | 400 | 空路径、相对路径、非法单层文件夹名 |
| `project_path_missing` | 422 | 路径不存在 |
| `project_path_not_dir` | 422 | 存在但不是目录，或路径中间某一级是文件 |
| `project_path_denied` | 422 | 无权访问、父目录不可写，或最终位置超出授权根 |
| `project_path_overlap` | 422 | 与已有项目根目录互相包含。`details.project_id`、`status`、`relation` |
| `project_path_forbidden_internal` | 422 | 与程序目录或用户数据目录相同或互相包含。`details.scope` 为 `program` 或 `data` |
| `project_path_duplicate` | 409 | 同一最终目录已登记。`details.project_id`、`status`、`restorable` |
| `project_target_exists` | 409 | 新建时目标已经存在或创建后目录非空。引导改用登记，保留目录 |
| `project_busy` | 409 | Store 已有。活动运行中拒绝归档或重新绑定 |
| `not_found` | 404 | Store 已有。项目不存在 |

`project_target_exists` 已写入 API 文档第 1.3 节。归档重复的 `restorable` 为 true，文案提示恢复原项目。

`insert_project` 与 `relink_project` 在唯一索引冲突时回滚并转成 `project_path_duplicate`，`details` 含已有项目的 `project_id`、`status` 和 `restorable`。

## 6. B1 验证

```powershell
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_projects.py
```

2026-09-24 在本机执行：9 项检查通过，0 项失败，0 项环境限制。已实际执行的内容包括中文和空格、大小写与尾部分隔符、8.3 短名、目录符号链接、junction、跨盘符 junction、双向重叠、归档占用、内部目录、缺失路径、ACL 拒绝访问和拒绝创建子目录。未另建 subst 盘；不同盘符指向同一目录由跨盘 junction 覆盖。

`verify_projects.py` 不写业务库，也不重复 `verify_store_schema.py` 的 CRUD。

## 7. B2 验证

```powershell
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_project_api.py
```

2026-09-24 在本机执行通过。覆盖无令牌、错误 Origin、登记、重复与归档可恢复、重叠、程序目录和数据目录、新建空目录、目标已存在、登记失败后保留目录、改名、重新绑定、活动运行拒绝、恢复时路径缺失，以及文件夹选择的取消和返回路径。原生窗口对象已创建并释放；自动检查不弹出窗口，取消和选中路径由替换后的选择函数返回。同日 `verify_store_schema.py` 与 `verify_backend.py` 仍通过。

## 8. B3 验证

```powershell
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_backend_paths.py
```

2026-09-24 在本机执行通过。覆盖项目读写、`..` 与绝对路径、junction 读写逃逸、数据目录与 Skill 只读、跨运行 artifacts、跨项目记忆、只读任务拒绝任意命令但允许固定 `git status`，以及可写命令的 cwd 和凭据环境。可写命令仍以当前 Windows 用户权限执行，不是操作系统文件沙箱。

## 9. B4 与 B5

```powershell
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_project_agent.py
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_projects.py
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_project_api.py
D:\X_X\AI coding\ARH\ARH_1\.venv\Scripts\python.exe scripts\verify_backend_paths.py
```

2026-09-25 在本机执行，四条命令都通过。`verify_projects.py` 为 9 项通过、0 项环境限制、0 项失败。

| 验收 | 结果 |
|---|---|
| A03 | `verify_project_api.py` 登记了含中文和空格的目录，目录里的原文件仍在。`verify_projects.py` 的 other drive 通过，覆盖另一盘符路径。 |
| A04 | 同一路径重复登记返回 409；子目录重叠返回 422；归档后再次登记仍冲突且 `restorable` 为 true。 |
| A05 | 新建目录为空。目标已存在返回 `project_target_exists` 且原文件还在。登记失败返回 `storage_failed` 和真实路径，目录保留，之后可以再登记。 |
| A06 | 改名不改磁盘文件夹名。重新绑定后 `project_id` 不变。活动运行中的重新绑定和归档返回 `project_busy`。会话发送闭环属于 WP-E，这次没有另跑一轮真实任务。 |
| A07 | 归档不删磁盘。路径删除后恢复仍是 archived；目录重新出现后可以恢复。没有项目硬删除接口。 |
| 路径逃逸 | `..`、绝对路径和 junction 读写均被拒绝。符号链接由 `verify_projects.py` 的 links 项覆盖。 |
| 只读运行 | 只读任务执行 `python` 返回 126；固定的 `git status` 可以执行。 |

未把可写命令记成系统沙箱。项目侧栏、发任务和排队仍分别属于 WP-F、WP-E。Gitee 模块还在旧入口里，清理由 WP-C 做；新装配不再用仓库地址选择项目根。
