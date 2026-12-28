"""项目路径规则。

负责 Windows 路径的最终位置、目录可用性和项目根目录之间的重叠判断。
Store 只保存这里产出的 root_path 与 root_path_key，不访问文件系统。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, Mapping, Sequence

from agent.core.settings import ARH_DATA_DIR, PROJECT_ROOT

PathRelation = Literal["equal", "contains", "contained", "disjoint"]

_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)
_INVALID_NAME_CHARS = frozenset('<>:"/\\|?*')
_MISSING_WINERRORS = frozenset({2, 3})
_DENIED_WINERRORS = frozenset({5, 65})


class ProjectPathError(Exception):
    """路径规则失败。code 与 API 文档对齐，由后续路由映射 HTTP 状态。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


@dataclass(frozen=True)
class ResolvedPath:
    """规范化后的最终路径。path 用于展示和入库；path_key 用于比较。"""

    path: str
    path_key: str


@dataclass(frozen=True)
class ProjectLocation:
    """重叠和重复判断使用的项目位置。root_path_key 必须来自本模块。"""

    project_id: str
    root_path_key: str
    status: str

    def __post_init__(self) -> None:
        if not self.project_id or not str(self.project_id).strip():
            raise ProjectPathError("invalid_request", "项目 ID 不能为空。")
        if self.status not in {"active", "archived"}:
            raise ProjectPathError(
                "invalid_request",
                "项目状态只接受 active 或 archived。",
                {"status": self.status},
            )
        if not self.root_path_key or not str(self.root_path_key).strip():
            raise ProjectPathError("invalid_request", "项目路径键不能为空。")
        object.__setattr__(self, "root_path_key", path_key(self.root_path_key))

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> ProjectLocation:
        return cls(
            project_id=str(row["project_id"]),
            root_path_key=str(row["root_path_key"]),
            status=str(row["status"]),
        )


@dataclass(frozen=True)
class PathPolicy:
    """不能登记为项目、也不能被项目包含的内部目录。"""

    program_dir: Path
    data_dir: Path

    @classmethod
    def from_settings(cls) -> PathPolicy:
        return cls(program_dir=PROJECT_ROOT, data_dir=ARH_DATA_DIR)


def path_key(path: str | Path) -> str:
    """生成比较键。调用前须先得到最终路径；本函数不访问文件系统。"""

    return _normalize_display(path).casefold()


def path_relation(left: str | Path, right: str | Path) -> PathRelation:
    """返回 left 相对 right 的关系。contains 表示 left 包含 right。"""

    left_parts = _path_parts(path_key(left))
    right_parts = _path_parts(path_key(right))
    if left_parts == right_parts:
        return "equal"
    if len(left_parts) < len(right_parts) and right_parts[: len(left_parts)] == left_parts:
        return "contains"
    if len(right_parts) < len(left_parts) and left_parts[: len(right_parts)] == right_parts:
        return "contained"
    return "disjoint"


def resolve_existing_directory(path: str) -> ResolvedPath:
    """把已存在的目录解析为最终位置。符号链接和 junction 解析到目标。"""

    text = _require_path_text(path)
    _require_absolute(text)
    display = _final_display(text)
    target = Path(display)
    if not target.is_dir():
        raise ProjectPathError("project_path_not_dir", "该路径不是目录。", {"path": display})
    _assert_listable(target)
    return ResolvedPath(display, path_key(display))


def resolve_within_root(root: str, candidate: str, *, must_exist: bool = False) -> ResolvedPath:
    """解析文件工具路径，并确认最终位置仍在授权根内。

    绝对路径按自身解析。相对路径只接在授权根后面。
    Python 在 Windows 上的 realpath 与系统实际打开的位置一致：先折叠 . 和 ..，
    再解析 junction、符号链接，以及尚未创建的末尾部分。
    """

    root_resolved = resolve_existing_directory(root)
    text = _require_candidate_text(candidate)
    pure = PureWindowsPath(text)
    if pure.is_absolute():
        target = text
    else:
        target = _join_under_root(root_resolved.path, pure)
    return _finish_contained(root_resolved.path_key, target, must_exist=must_exist)


def probe_path_accessible(root_path: str, *, root_path_key: str | None = None) -> bool:
    """查询时探测目录是否仍可访问。结果不写入项目状态。"""

    try:
        resolved = resolve_existing_directory(root_path)
    except ProjectPathError:
        return False
    if root_path_key is not None and resolved.path_key != path_key(root_path_key):
        return False
    return True


def default_project_name(resolved: ResolvedPath) -> str:
    name = Path(resolved.path).name
    return name or resolved.path


def prepare_register(
    path: str,
    projects: Sequence[ProjectLocation],
    *,
    policy: PathPolicy | None = None,
) -> ResolvedPath:
    """登记已有目录前的校验。不创建目录，也不写 Store。"""

    resolved = resolve_existing_directory(path)
    _reject_internal(resolved, policy or PathPolicy.from_settings())
    _reject_conflicts(resolved, projects)
    return resolved


def prepare_create(
    parent_path: str,
    folder_name: str,
    projects: Sequence[ProjectLocation],
    *,
    policy: PathPolicy | None = None,
) -> ResolvedPath:
    """校验新建空目录的父目录和单层名称。此时尚不创建目标。"""

    name = _validate_folder_name(folder_name)
    parent = resolve_existing_directory(parent_path)
    _assert_can_add_subdirectory(Path(parent.path))
    candidate = Path(parent.path) / name
    if os.path.lexists(candidate):
        raise ProjectPathError(
            "project_target_exists",
            "目标已存在，请改用登记已有目录。",
            {"path": _normalize_display(candidate)},
        )
    resolved = ResolvedPath(_normalize_display(candidate), path_key(candidate))
    active_policy = policy or PathPolicy.from_settings()
    _reject_internal(resolved, active_policy)
    _reject_conflicts(resolved, projects)
    return resolved


def prepare_relink(
    path: str,
    *,
    project_id: str,
    projects: Sequence[ProjectLocation],
    policy: PathPolicy | None = None,
) -> ResolvedPath:
    """重新绑定前校验新目录。活动运行由 Store 拒绝，本函数不查询运行。"""

    if not project_id or not str(project_id).strip():
        raise ProjectPathError("invalid_request", "项目 ID 不能为空。")
    resolved = resolve_existing_directory(path)
    _reject_internal(resolved, policy or PathPolicy.from_settings())
    _reject_conflicts(resolved, projects, ignore_project_id=project_id)
    return resolved


def prepare_restore(
    project: ProjectLocation,
    projects: Sequence[ProjectLocation],
    *,
    root_path: str,
    policy: PathPolicy | None = None,
) -> ResolvedPath:
    """恢复前重新校验原路径。路径无效时不创建目录。"""

    resolved = resolve_existing_directory(root_path)
    if resolved.path_key != project.root_path_key:
        raise ProjectPathError(
            "project_path_denied",
            "路径已指向其他位置，请重新绑定。",
            {"path": resolved.path, "project_id": project.project_id},
        )
    _reject_internal(resolved, policy or PathPolicy.from_settings())
    _reject_conflicts(resolved, projects, ignore_project_id=project.project_id)
    return resolved


def confirm_created(
    expected: ResolvedPath,
    projects: Sequence[ProjectLocation],
    *,
    policy: PathPolicy | None = None,
    require_empty: bool = True,
) -> ResolvedPath:
    """目录创建后再次确认最终位置。确认失败时保留该目录。"""

    if not os.path.lexists(expected.path):
        raise ProjectPathError("project_path_missing", "路径不存在。", {"path": expected.path})
    resolved = resolve_existing_directory(expected.path)
    if resolved.path_key != expected.path_key:
        raise ProjectPathError(
            "invalid_request",
            "创建后的最终路径与预期不一致，已保留该目录。",
            {"path": resolved.path, "expected": expected.path},
        )
    if require_empty and _first_entry(Path(resolved.path)) is not None:
        raise ProjectPathError(
            "project_target_exists",
            "新建目录不为空，已保留该目录，请改用登记。",
            {"path": resolved.path},
        )
    active_policy = policy or PathPolicy.from_settings()
    _reject_internal(resolved, active_policy)
    _reject_conflicts(resolved, projects)
    return resolved


def create_empty_project_directory(
    expected: ResolvedPath,
    projects: Sequence[ProjectLocation],
    *,
    policy: PathPolicy | None = None,
) -> ResolvedPath:
    """创建单层空目录并确认最终位置。失败时不删除已经创建的目录。"""

    target = Path(expected.path)
    if os.path.lexists(target):
        raise ProjectPathError(
            "project_target_exists",
            "目标已存在，请改用登记已有目录。",
            {"path": expected.path},
        )
    try:
        target.mkdir(parents=False, exist_ok=False)
    except FileExistsError as exc:
        raise ProjectPathError(
            "project_target_exists",
            "目标已存在，请改用登记已有目录。",
            {"path": expected.path},
        ) from exc
    except OSError as exc:
        _raise_for_os(expected.path, exc)
    return confirm_created(expected, projects, policy=policy, require_empty=True)


def _require_path_text(value: str) -> str:
    if not isinstance(value, str):
        raise ProjectPathError("invalid_request", "路径必须是字符串。")
    text = value.strip()
    if not text:
        raise ProjectPathError("invalid_request", "路径不能为空。")
    if "\x00" in text:
        raise ProjectPathError("invalid_request", "路径包含无效字符。")
    return text


def _require_candidate_text(value: str) -> str:
    if not isinstance(value, str):
        raise ProjectPathError("invalid_request", "路径必须是字符串。")
    if "\x00" in value:
        raise ProjectPathError("invalid_request", "路径包含无效字符。")
    return value.strip()


def _require_absolute(text: str) -> None:
    if not PureWindowsPath(text).is_absolute():
        raise ProjectPathError("invalid_request", "请输入 Windows 绝对路径。", {"path": text})


def _validate_folder_name(name: str) -> str:
    if not isinstance(name, str) or name.strip() == "":
        raise ProjectPathError("invalid_request", "文件夹名称不能为空。")
    if name != name.strip() or name.endswith("."):
        raise ProjectPathError("invalid_request", "文件夹名称不能包含首尾空格，也不能以句点结尾。", {"folder_name": name})
    if name in {".", ".."} or any(char in _INVALID_NAME_CHARS or ord(char) < 32 for char in name):
        raise ProjectPathError("invalid_request", "文件夹名称只能是单层名称。", {"folder_name": name})
    if len(name) > 255:
        raise ProjectPathError("invalid_request", "文件夹名称过长。", {"folder_name": name})
    reserved = name.split(".", 1)[0].upper()
    if reserved in _RESERVED_NAMES:
        raise ProjectPathError("invalid_request", "文件夹名称是 Windows 保留名称。", {"folder_name": name})
    return name


def _normalize_display(value: str | Path) -> str:
    text = str(value).strip().replace("/", "\\")
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    text = os.path.normpath(text)
    if len(text) == 2 and text[1] == ":":
        return text + "\\"
    if len(text) == 3 and text[1] == ":" and text[2] == "\\":
        return text
    return text.rstrip("\\")


def _path_parts(key: str) -> tuple[str, ...]:
    return tuple(part.casefold() for part in PureWindowsPath(key).parts)


def _final_display(path: str | Path) -> str:
    try:
        final = os.path.realpath(path, strict=True)
    except OSError as exc:
        _raise_for_os(str(path), exc)
    return _normalize_display(final)


def _raise_for_os(path: str, exc: OSError) -> None:
    winerror = getattr(exc, "winerror", None)
    if isinstance(exc, FileNotFoundError) or exc.errno == 2 or winerror in _MISSING_WINERRORS:
        raise ProjectPathError("project_path_missing", "路径不存在。", {"path": path}) from exc
    if isinstance(exc, NotADirectoryError):
        raise ProjectPathError("project_path_not_dir", "该路径不是目录。", {"path": path}) from exc
    if isinstance(exc, PermissionError) or exc.errno == 13 or winerror in _DENIED_WINERRORS:
        raise ProjectPathError("project_path_denied", "无权访问该路径。", {"path": path}) from exc
    if winerror in {123, 161, 206}:
        raise ProjectPathError("invalid_request", "路径格式无效。", {"path": path}) from exc
    raise ProjectPathError("project_path_denied", "无法解析该路径。", {"path": path}) from exc


def _assert_listable(directory: Path) -> None:
    try:
        with os.scandir(directory) as entries:
            next(entries, None)
    except PermissionError as exc:
        raise ProjectPathError("project_path_denied", "无权访问该目录。", {"path": str(directory)}) from exc
    except OSError as exc:
        _raise_for_os(str(directory), exc)


def _first_entry(directory: Path) -> os.DirEntry[str] | None:
    try:
        with os.scandir(directory) as entries:
            return next(entries, None)
    except OSError as exc:
        _raise_for_os(str(directory), exc)


def _assert_can_add_subdirectory(directory: Path) -> None:
    if os.name != "nt":
        if not os.access(directory, os.W_OK):
            raise ProjectPathError("project_path_denied", "父目录不可写。", {"path": str(directory)})
        return
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.CreateFileW(
        str(directory),
        0x0004,
        0x00000007,
        None,
        3,
        0x02000000,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if not handle or handle == invalid:
        error = ctypes.get_last_error()
        message = "父目录不可写。" if error == 5 else "无权在父目录中新建文件夹。"
        raise ProjectPathError("project_path_denied", message, {"path": str(directory), "os_error": error})
    kernel32.CloseHandle(ctypes.c_void_p(handle))


def _join_under_root(root: str, relative: PureWindowsPath) -> str:
    if relative.drive or relative.anchor:
        raise ProjectPathError("project_path_denied", "路径超出授权目录。", {"path": str(relative)})
    combined = Path(root)
    for part in relative.parts:
        combined = combined / part
    return str(combined)


def _nearest_existing(path: Path) -> Path:
    current = path
    while not os.path.lexists(current):
        parent = current.parent
        if parent == current:
            return current
        current = parent
    return current


def _finish_contained(root_key: str, target: str, *, must_exist: bool) -> ResolvedPath:
    try:
        final = os.path.realpath(target)
    except OSError as exc:
        _raise_for_os(target, exc)
    display = _normalize_display(final)
    resolved_key = path_key(display)
    if path_relation(resolved_key, root_key) not in {"equal", "contained"}:
        raise ProjectPathError("project_path_denied", "路径超出授权目录。", {"path": display})
    nearest = _nearest_existing(Path(display))
    if not os.path.lexists(nearest):
        if must_exist:
            raise ProjectPathError("project_path_missing", "路径不存在。", {"path": display})
        return ResolvedPath(display, resolved_key)
    try:
        nearest_display = _final_display(nearest)
    except ProjectPathError as exc:
        if exc.code == "project_path_missing":
            raise ProjectPathError("project_path_missing", "路径不存在。", {"path": display}) from exc
        raise
    nearest_key = path_key(nearest_display)
    if path_relation(nearest_key, root_key) not in {"equal", "contained"}:
        raise ProjectPathError("project_path_denied", "路径超出授权目录。", {"path": nearest_display})
    if nearest_key != resolved_key and not Path(nearest_display).is_dir():
        raise ProjectPathError(
            "project_path_not_dir",
            "路径中的某一级不是目录。",
            {"path": nearest_display},
        )
    if must_exist and not os.path.exists(display):
        raise ProjectPathError("project_path_missing", "路径不存在。", {"path": display})
    return ResolvedPath(display, resolved_key)


def _boundary_path(raw: Path) -> ResolvedPath:
    if os.path.lexists(raw):
        display = _final_display(raw)
        return ResolvedPath(display, path_key(display))
    current = raw
    tail: list[str] = []
    while not os.path.lexists(current):
        parent = current.parent
        if parent == current:
            break
        tail.append(current.name)
        current = parent
    tail.reverse()
    if os.path.lexists(current):
        base = _final_display(current)
    else:
        base = _normalize_display(current)
    display = _normalize_display(Path(base, *tail))
    return ResolvedPath(display, path_key(display))


def _reject_internal(resolved: ResolvedPath, policy: PathPolicy) -> None:
    boundaries = (
        ("program", "ARH程序目录", policy.program_dir),
        ("data", "ARH用户数据目录", policy.data_dir),
    )
    for scope, label, raw in boundaries:
        boundary = _boundary_path(Path(raw))
        relation = path_relation(resolved.path_key, boundary.path_key)
        if relation == "disjoint":
            continue
        if relation == "equal":
            message = f"不能把{label}登记为项目。"
        elif relation == "contained":
            message = f"该目录位于{label}内。"
        else:
            message = f"该目录包含{label}。"
        raise ProjectPathError(
            "project_path_forbidden_internal",
            message,
            {"path": resolved.path, "scope": scope, "relation": relation},
        )


def _reject_conflicts(
    resolved: ResolvedPath,
    projects: Sequence[ProjectLocation],
    *,
    ignore_project_id: str | None = None,
) -> None:
    for project in projects:
        if ignore_project_id is not None and project.project_id == ignore_project_id:
            continue
        relation = path_relation(resolved.path_key, project.root_path_key)
        if relation == "equal":
            restorable = project.status == "archived"
            message = "该目录已归档为项目，请恢复原项目。" if restorable else "该目录已登记为项目。"
            raise ProjectPathError(
                "project_path_duplicate",
                message,
                {
                    "project_id": project.project_id,
                    "status": project.status,
                    "restorable": restorable,
                },
            )
        if relation == "disjoint":
            continue
        message = (
            "该目录包含已有项目，请打开已有项目。"
            if relation == "contains"
            else "该目录位于已有项目内，请打开已有项目。"
        )
        raise ProjectPathError(
            "project_path_overlap",
            message,
            {
                "project_id": project.project_id,
                "status": project.status,
                "relation": relation,
            },
        )
