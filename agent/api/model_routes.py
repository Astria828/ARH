from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Response
from fastapi.responses import JSONResponse

from agent.core import credentials, model_profiles
from agent.core.graph import get_store
from agent.store import StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.config_access import DEFAULT_PROTOCOL, UNSET
from agent.store.run_access import is_usable_for_agent

model_router = APIRouter(prefix="/dashboard/api")
_PROFILE_TEXT_FIELDS = ("name", "provider", "protocol", "base_url", "model", "api_key")
_PROFILE_FIELDS = {*_PROFILE_TEXT_FIELDS, "request_options", "clear_api_key"}


def _body(data: Any, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise StoreValidationError("请求体必须是 JSON 对象。")
    if data.keys() - allowed:
        raise StoreValidationError("请求包含不支持的字段。")
    return data.copy()


def _profile_fields(body: Any) -> tuple[dict[str, Any], str, bool]:
    fields = _body(body, _PROFILE_FIELDS)
    for field in _PROFILE_TEXT_FIELDS:
        if field in fields and not isinstance(fields[field], str):
            raise StoreValidationError(f"{field} 必须是字符串。")
    if fields.pop("protocol", DEFAULT_PROTOCOL) != DEFAULT_PROTOCOL:
        raise StoreValidationError("第一阶段只支持 openai_chat_completions。")
    if "request_options" in fields and not isinstance(fields["request_options"], dict):
        raise StoreValidationError("request_options 必须是对象。")
    clear = fields.pop("clear_api_key", False)
    if not isinstance(clear, bool):
        raise StoreValidationError("clear_api_key 必须是布尔值。")
    return fields, fields.pop("api_key", "").strip(), clear


def _nullable_id(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise StoreValidationError("模型档案 ID 必须是非空字符串或 null。")
    return value.strip()


@model_router.get("/model-profiles")
def list_model_profiles() -> list[dict[str, Any]]:
    with model_profiles.profile_lock:
        return [model_profiles.profile_payload(row) for row in get_store().list_model_profiles()]


@model_router.post("/model-profiles", status_code=201)
def create_model_profile(body: Any = Body(default=None)) -> dict[str, Any]:
    fields, api_key, clear = _profile_fields(body)
    if clear or not {"name", "provider", "model"} <= fields.keys():
        raise StoreValidationError("新档案需要 name、provider 和 model，且不能提交清除密钥操作。")
    return model_profiles.profile_payload(model_profiles.create_profile(get_store(), fields, api_key))


@model_router.patch("/model-profiles/{profile_id}")
def update_model_profile(profile_id: str, body: Any = Body(default=None)) -> dict[str, Any]:
    fields, api_key, clear = _profile_fields(body)
    return model_profiles.profile_payload(model_profiles.update_profile(get_store(), profile_id, fields, api_key, clear))


@model_router.post("/model-profiles/{profile_id}/copy", status_code=201)
def copy_model_profile(profile_id: str, body: Any = Body(default=None)) -> dict[str, Any]:
    data = _body(body if body is not None else {}, {"name"})
    name = data.get("name")
    if "name" in data and (not isinstance(name, str) or not name.strip()):
        raise StoreValidationError("档案名称不能为空。")
    with model_profiles.profile_lock:
        return model_profiles.profile_payload(get_store().copy_model_profile(profile_id, name=name))


@model_router.post("/model-profiles/{profile_id}/test")
def test_model_profile(profile_id: str) -> dict[str, Any]:
    return model_profiles.test_profile(get_store(), profile_id)


@model_router.delete("/model-profiles/{profile_id}")
def delete_model_profile(profile_id: str) -> Response:
    pending = model_profiles.delete_profile(get_store(), profile_id)
    return Response(status_code=204) if pending is None else JSONResponse(pending, status_code=202)


@model_router.get("/model-profiles/{profile_id}/references")
def model_profile_references(profile_id: str) -> dict[str, Any]:
    return get_store().list_model_profile_references(profile_id)


@model_router.get("/settings")
def get_settings() -> dict[str, str | None]:
    return {"default_model_profile_id": get_store().get_default_model_profile_id()}


@model_router.patch("/settings")
def update_settings(body: Any = Body(default=None)) -> dict[str, str | None]:
    data = _body(body, {"default_model_profile_id"})
    with model_profiles.profile_lock:
        if "default_model_profile_id" in data:
            get_store().set_default_model_profile_id(_nullable_id(data["default_model_profile_id"]))
        return get_settings()


@model_router.patch("/threads/{thread_id}")
def update_thread_model(thread_id: str, body: Any = Body(default=None)) -> dict[str, Any]:
    data = _body(body, {"model_profile_id"})
    profile_id = _nullable_id(data["model_profile_id"]) if "model_profile_id" in data else UNSET
    store = get_store()
    with model_profiles.profile_lock:
        if isinstance(profile_id, str):
            profile = store.get_model_profile(profile_id)
            if profile is None:
                raise StoreNotFoundError("模型档案不存在。", details={"profile_id": profile_id})
            if profile["deletion_pending"]:
                raise StoreConflictError("deletion_pending", "该模型档案正在删除中。")
            if not is_usable_for_agent(profile):
                raise StoreConflictError("model_not_usable", "请先通过该模型档案的连接测试。")
        thread = store.update_thread_model_profile(thread_id, profile_id)
        return {
            "thread_id": thread_id,
            "model_profile_id": thread["model_profile_id"],
            "resolved_model": model_profiles.resolved_model_payload(store, thread),
        }


@model_router.get("/github/credential")
def get_github_credential() -> dict[str, Any]:
    token = credentials.read(credentials.GITHUB_TARGET)
    return {"has_token": bool(token), "token_hint": credentials.mask(token) if token else None}


@model_router.put("/github/credential")
def put_github_credential(body: Any = Body(default=None)) -> dict[str, Any]:
    data = _body(body, {"token"})
    if not isinstance(data.get("token"), str):
        raise StoreValidationError("token 必须是字符串。")
    token = data["token"].strip()
    if token:
        credentials.validate_token(token)
        credentials.write(credentials.GITHUB_TARGET, token)
    return get_github_credential()


@model_router.delete("/github/credential", status_code=204)
def delete_github_credential() -> Response:
    credentials.delete(credentials.GITHUB_TARGET)
    return Response(status_code=204)
