"""项目管理 HTTP 接口。

路径规则来自领域层，持久化来自 WP-A Store。本模块不判断符号链接。
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Query
from fastapi.responses import JSONResponse

from agent.backends.workspace import VIRTUAL_PROJECT, RunMount, RunWorkspace
from agent.core.folder_picker import FolderPickerError, pick_folder
from agent.core.graph import get_langgraph_store, get_store
from agent.core.http_errors import error_response
from agent.core.model_profiles import profile_lock
from agent.core.project_environment import ProjectEnvironment
from agent.core.project_rules import ProjectRules
from agent.core.repo_memory import InvalidProjectMemory, ProjectMemoryConflict, get_project_memory, save_project_memory
from agent.core.projects import (
    ProjectLocation,
    ProjectPathError,
    ResolvedPath,
    create_empty_project_directory,
    default_project_name,
    prepare_create,
    prepare_register,
    prepare_relink,
    prepare_restore,
    probe_path_accessible,
)
from agent.store.errors import StoreConflictError, StoreError, StoreNotFoundError, StoreValidationError

logger = logging.getLogger("agent.api.projects")

project_router = APIRouter(prefix="/dashboard/api")

_HTTP_STATUS = {
    "invalid_request": 400,
    "not_found": 404,
    "project_path_missing": 422,
    "project_path_not_dir": 422,
    "project_path_denied": 422,
    "project_path_overlap": 422,
    "project_path_forbidden_internal": 422,
    "project_path_duplicate": 409,
    "project_target_exists": 409,
    "project_busy": 409,
    "project_archived": 409,
    "model_not_usable": 409,
    "model_in_use": 409,
    "deletion_pending": 409,
    "storage_failed": 500,
}


@project_router.get("/projects")
def list_projects(status: str = "active") -> JSONResponse:
    store = get_store()
    try:
        rows = store.list_projects(status=status)
    except StoreError as exc:
        return _from_store(exc)
    return JSONResponse(content=[_project_payload(row) for row in rows])


@project_router.post("/projects/browse")
def browse_project(body: Any = Body(default=None)) -> JSONResponse:
    data = _object_body(body)
    if isinstance(data, JSONResponse):
        return data
    unknown = _unknown(data, {"purpose"})
    if unknown is not None:
        return unknown
    purpose = data.get("purpose")
    if purpose not in {"existing", "parent"}:
        return error_response(400, "invalid_request", "purpose 只能是 existing 或 parent。")
    try:
        picked = pick_folder(purpose)
    except ProjectPathError as exc:
        return _from_code(exc.code, exc.message, exc.details)
    except FolderPickerError:
        logger.exception("folder picker failed")
        return error_response(500, "storage_failed", "无法打开文件夹选择窗口。")
    if picked.cancelled:
        return JSONResponse(content={"cancelled": True})
    return JSONResponse(content={"cancelled": False, "path": picked.path})


@project_router.post("/projects")
def create_project(body: Any = Body(default=None)) -> JSONResponse:
    data = _object_body(body)
    if isinstance(data, JSONResponse):
        return data
    action = data.get("action")
    if action == "register":
        return _register(data)
    if action == "create":
        return _create(data)
    return error_response(400, "invalid_request", "action 只能是 register 或 create。")


@project_router.get("/projects/{project_id}")
def get_project(project_id: str) -> JSONResponse:
    row = get_store().get_project(project_id)
    if row is None:
        return error_response(404, "not_found", "项目不存在。", {"project_id": project_id})
    return JSONResponse(content=_project_payload(row))


@project_router.get("/projects/{project_id}/rules")
def get_project_rules(project_id: str, path: str = Query(default=VIRTUAL_PROJECT, max_length=1024)) -> JSONResponse:
    row = get_store().get_project(project_id)
    if row is None:
        return error_response(404, "not_found", "项目不存在。", {"project_id": project_id})
    root = str(row["root_path"])
    if not probe_path_accessible(root, root_path_key=str(row["root_path_key"])):
        return error_response(422, "project_path_missing", "项目路径不可用，请重新绑定。")
    workspace = RunWorkspace([RunMount(VIRTUAL_PROJECT, root, "read")])
    path = path.strip() or VIRTUAL_PROJECT
    try:
        rules = ProjectRules(workspace).for_path(path, directory=path.endswith(("/", "\\")))
    except (PermissionError, ProjectPathError):
        return error_response(422, "project_path_denied", "请输入当前项目内可访问的文件或目录路径。")
    return JSONResponse(content={"rules": [rule.source_info() for rule in rules]})


@project_router.get("/projects/{project_id}/environment")
def get_project_environment(project_id: str) -> JSONResponse:
    row = get_store().get_project(project_id)
    if row is None:
        return error_response(404, "not_found", "项目不存在。", {"project_id": project_id})
    root = str(row["root_path"])
    if not probe_path_accessible(root, root_path_key=str(row["root_path_key"])):
        return error_response(422, "project_path_missing", "项目路径不可用，请重新绑定。")
    try:
        return JSONResponse(content=ProjectEnvironment(Path(root)).inspect())
    except OSError:
        return error_response(422, "project_path_denied", "无法读取项目环境。请检查项目目录的访问权限。")


@project_router.get("/projects/{project_id}/memory")
def read_project_memory(project_id: str) -> JSONResponse:
    if get_store().get_project(project_id) is None:
        return error_response(404, "not_found", "项目不存在。")
    return JSONResponse(content=asdict(get_project_memory(get_langgraph_store(), project_id)))


@project_router.patch("/projects/{project_id}/memory")
def patch_project_memory(project_id: str, body: Any = Body(default=None)) -> JSONResponse:
    if get_store().get_project(project_id) is None:
        return error_response(404, "not_found", "项目不存在。")
    data = _object_body(body)
    if isinstance(data, JSONResponse):
        return data
    unknown = _unknown(data, {"revision", "enabled", "content"})
    if unknown is not None:
        return unknown
    revision = data.get("revision")
    if type(revision) is not int or revision < 0:
        return error_response(400, "invalid_request", "请提供待编辑记忆的版本。")
    if not (data.keys() & {"enabled", "content"}):
        return error_response(400, "invalid_request", "请指定记忆内容或启用状态。")
    if ("enabled" in data and not isinstance(data["enabled"], bool)) or (
        "content" in data and not isinstance(data["content"], str)
    ):
        return error_response(400, "invalid_request", "记忆内容须为文本，启用状态须为布尔值。")
    try:
        memory = save_project_memory(
            get_langgraph_store(), project_id, expected_revision=revision,
            content=data.get("content"), enabled=data.get("enabled"),
        )
    except ProjectMemoryConflict:
        return error_response(409, "memory_revision_conflict", "项目记忆已有新版本。请核对内容后再保存。")
    except InvalidProjectMemory as exc:
        return error_response(400, "invalid_request", str(exc))
    return JSONResponse(content=asdict(memory))


@project_router.patch("/projects/{project_id}")
def patch_project(project_id: str, body: Any = Body(default=None)) -> JSONResponse:
    data = _object_body(body)
    if isinstance(data, JSONResponse):
        return data
    unknown = _unknown(data, {"name", "default_model_profile_id"})
    if unknown is not None:
        return unknown
    if not data:
        return error_response(400, "invalid_request", "没有要修改的字段。")
    kwargs: dict[str, Any] = {}
    if "name" in data:
        name = data["name"]
        if not isinstance(name, str) or not name.strip():
            return error_response(400, "invalid_request", "项目名称不能为空。")
        kwargs["name"] = name.strip()
    if "default_model_profile_id" in data:
        profile_id = data["default_model_profile_id"]
        if profile_id is not None and not isinstance(profile_id, str):
            return error_response(400, "invalid_request", "默认模型必须是字符串或 null。")
        if isinstance(profile_id, str) and not profile_id.strip():
            return error_response(400, "invalid_request", "默认模型不能为空。清除请传 null。")
        kwargs["default_model_profile_id"] = None if profile_id is None else profile_id.strip()
    try:
        with profile_lock:
            row = get_store().update_project(project_id, **kwargs)
    except StoreError as exc:
        return _from_store(exc)
    return JSONResponse(content=_project_payload(row))


@project_router.post("/projects/{project_id}/relink")
def relink_project(project_id: str, body: Any = Body(default=None)) -> JSONResponse:
    data = _object_body(body)
    if isinstance(data, JSONResponse):
        return data
    unknown = _unknown(data, {"path"})
    if unknown is not None:
        return unknown
    path = data.get("path")
    if not isinstance(path, str):
        return error_response(400, "invalid_request", "路径必须是字符串。")
    store = get_store()
    if store.get_project(project_id) is None:
        return error_response(404, "not_found", "项目不存在。", {"project_id": project_id})
    try:
        resolved = prepare_relink(path, project_id=project_id, projects=_locations(store))
        row = store.relink_project(project_id, root_path=resolved.path, root_path_key=resolved.path_key)
    except ProjectPathError as exc:
        return _from_code(exc.code, exc.message, exc.details)
    except StoreError as exc:
        return _from_store(exc)
    except Exception:
        logger.exception("project relink failed")
        return error_response(500, "storage_failed", "项目保存失败。")
    return JSONResponse(content=_project_payload(row))


@project_router.post("/projects/{project_id}/archive")
def archive_project(project_id: str) -> JSONResponse:
    try:
        row = get_store().archive_project(project_id)
    except StoreError as exc:
        return _from_store(exc)
    return JSONResponse(content=_project_payload(row))


@project_router.post("/projects/{project_id}/restore")
def restore_project(project_id: str) -> JSONResponse:
    store = get_store()
    current = store.get_project(project_id)
    if current is None:
        return error_response(404, "not_found", "项目不存在。", {"project_id": project_id})
    if current["status"] != "active":
        try:
            prepare_restore(
                ProjectLocation.from_row(current),
                _locations(store),
                root_path=str(current["root_path"]),
            )
            current = store.restore_project(project_id)
        except ProjectPathError as exc:
            return _from_code(exc.code, exc.message, exc.details)
        except StoreError as exc:
            return _from_store(exc)
        except Exception:
            logger.exception("project restore failed")
            return error_response(500, "storage_failed", "项目保存失败。")
    return JSONResponse(content=_project_payload(current))


def _register(data: dict[str, Any]) -> JSONResponse:
    unknown = _unknown(data, {"action", "path", "name"})
    if unknown is not None:
        return unknown
    path = data.get("path")
    if not isinstance(path, str):
        return error_response(400, "invalid_request", "路径必须是字符串。")
    store = get_store()
    try:
        resolved = prepare_register(path, _locations(store))
        row = store.insert_project(
            name=_chosen_name(data.get("name"), resolved),
            root_path=resolved.path,
            root_path_key=resolved.path_key,
        )
    except ProjectPathError as exc:
        return _from_code(exc.code, exc.message, exc.details)
    except StoreError as exc:
        return _from_store(exc)
    except Exception:
        logger.exception("project register failed")
        return error_response(500, "storage_failed", "项目保存失败。")
    return JSONResponse(status_code=201, content=_project_payload(row))


def _create(data: dict[str, Any]) -> JSONResponse:
    unknown = _unknown(data, {"action", "parent_path", "folder_name", "name"})
    if unknown is not None:
        return unknown
    parent_path = data.get("parent_path")
    folder_name = data.get("folder_name")
    if not isinstance(parent_path, str):
        return error_response(400, "invalid_request", "父目录必须是字符串。")
    if not isinstance(folder_name, str):
        return error_response(400, "invalid_request", "文件夹名称必须是字符串。")
    store = get_store()
    created: ResolvedPath | None = None
    try:
        locations = _locations(store)
        expected = prepare_create(parent_path, folder_name, locations)
        name = _chosen_name(data.get("name"), expected)
        created = create_empty_project_directory(expected, locations)
        row = store.insert_project(
            name=name,
            root_path=created.path,
            root_path_key=created.path_key,
        )
    except ProjectPathError as exc:
        return _from_code(exc.code, exc.message, exc.details)
    except StoreError as exc:
        return _from_store(exc, kept_path=None if created is None else created.path)
    except Exception:
        logger.exception("project create failed")
        if created is not None:
            return error_response(
                500,
                "storage_failed",
                "目录已创建，但登记失败。请改用登记已有目录。",
                {"path": created.path},
            )
        return error_response(500, "storage_failed", "项目保存失败。")
    return JSONResponse(status_code=201, content=_project_payload(row))


def _locations(store: Any) -> list[ProjectLocation]:
    return [ProjectLocation.from_row(row) for row in store.list_projects(status="all")]


def _chosen_name(raw: Any, resolved: ResolvedPath) -> str:
    if raw is None:
        return default_project_name(resolved)
    if not isinstance(raw, str) or not raw.strip():
        raise ProjectPathError("invalid_request", "项目名称不能为空。")
    return raw.strip()


def _project_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "project_id": row["project_id"],
        "name": row["name"],
        "root_path": row["root_path"],
        "status": row["status"],
        "default_model_profile_id": row["default_model_profile_id"],
        "path_accessible": probe_path_accessible(str(row["root_path"]), root_path_key=str(row["root_path_key"])),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "archived_at": row["archived_at"],
    }


def _object_body(body: Any) -> dict[str, Any] | JSONResponse:
    if not isinstance(body, dict):
        return error_response(400, "invalid_request", "请求体必须是 JSON 对象。")
    return body


def _unknown(body: dict[str, Any], allowed: set[str]) -> JSONResponse | None:
    extra = sorted(set(body) - allowed)
    if not extra:
        return None
    return error_response(400, "invalid_request", "请求包含不能识别的字段。", {"fields": extra})


def _from_store(exc: StoreError, *, kept_path: str | None = None) -> JSONResponse:
    details = dict(exc.details)
    message = exc.message
    if exc.code == "project_path_duplicate":
        status = details.get("status")
        if "restorable" not in details and status in {"active", "archived"}:
            details["restorable"] = status == "archived"
        if details.get("restorable") and "恢复" not in message:
            message = "该目录已归档为项目，请恢复原项目。"
    if kept_path:
        details.setdefault("path", kept_path)
    return _from_code(exc.code, message, details, exc)


def _from_code(
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    exc: StoreError | None = None,
) -> JSONResponse:
    if code in _HTTP_STATUS:
        status_code = _HTTP_STATUS[code]
    elif isinstance(exc, StoreNotFoundError):
        status_code = 404
    elif isinstance(exc, StoreValidationError):
        status_code = 400
    elif isinstance(exc, StoreConflictError):
        status_code = 409
    else:
        status_code = 500
        code = "storage_failed"
    return error_response(status_code, code, message, details)
