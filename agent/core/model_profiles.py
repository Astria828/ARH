from __future__ import annotations

import sqlite3
from threading import RLock
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import SecretStr

from agent.core import credentials
from agent.core.model import ModelContext, probe_model
from agent.store import LocalSqliteStore, StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.config_access import UNSET
from agent.store.run_access import SNAPSHOT_KEYS, is_usable_for_agent

# Only local DB/credential operations hold this lock. Network probes release it.
profile_lock = RLock()
_CONNECTION_FIELDS = ("name", "provider", "model", "base_url", "request_options")
_PUBLIC_FIELDS = (
    *SNAPSHOT_KEYS, "api_key_hint", "test_status", "test_detail",
    "deletion_pending", "deletion_error", "created_at", "updated_at",
)


def profile_payload(profile: dict[str, Any]) -> dict[str, Any]:
    return {
        **{field: profile[field] for field in _PUBLIC_FIELDS},
        "has_api_key": bool(profile["api_key_ref"]),
    }


def _validate_base_url(value: str) -> None:
    if not value.strip():
        return  # Store applies the OpenAI default or rejects an empty custom URL.
    try:
        raw_url = value.strip()
        parsed = urlsplit(raw_url)
        valid = (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            and not any(char.isspace() or ord(char) < 32 for char in raw_url)
            and all(char not in raw_url for char in "?#\\")
            and (parsed.port is None or parsed.port > 0)
        )
    except ValueError:
        valid = False
    if not valid:
        raise StoreValidationError("Base URL 必须是有效的 HTTP(S) 地址，且不含凭据、查询参数或片段。")


def _require_profile(store: LocalSqliteStore, profile_id: str) -> dict[str, Any]:
    profile = store.get_model_profile(profile_id)
    if profile is None:
        raise StoreNotFoundError("模型档案不存在。", details={"profile_id": profile_id})
    if profile["deletion_pending"]:
        raise StoreConflictError("deletion_pending", "该模型档案正在删除中。", {"profile_id": profile_id})
    return profile


def create_profile(store: LocalSqliteStore, fields: dict[str, Any], api_key: str) -> dict[str, Any]:
    _validate_base_url(fields.get("base_url", ""))
    credentials.validate_token(api_key)
    profile_id = str(uuid4())
    target = credentials.model_target(profile_id)
    with profile_lock:
        profile = store.create_model_profile(
            **fields,
            profile_id=profile_id,
            api_key_ref=target if api_key else None,
            api_key_hint=credentials.mask(api_key) if api_key else None,
        )
        if api_key:
            try:
                credentials.write(target, api_key)
            except credentials.CredentialError:
                store.begin_delete_model_profile(profile_id)
                store.finalize_delete_model_profile(profile_id)
                raise
        return profile


def update_profile(
    store: LocalSqliteStore,
    profile_id: str,
    fields: dict[str, Any],
    api_key: str,
    clear_api_key: bool,
) -> dict[str, Any]:
    _validate_base_url(fields.get("base_url", ""))
    credentials.validate_token(api_key)
    if api_key and clear_api_key:
        raise StoreValidationError("替换密钥与清除密钥不能同时提交。")
    with profile_lock:
        previous = _require_profile(store, profile_id)
        if not api_key and (not clear_api_key or not previous["api_key_ref"]):
            return store.update_model_profile(profile_id, **fields) if fields else previous

        target = credentials.model_target(profile_id)
        # Invalidate before touching Windows. If the process stops between writes,
        # the persisted profile still requires a fresh test before use.
        profile = store.update_model_profile(
            profile_id,
            **fields,
            api_key_ref=target if api_key else previous["api_key_ref"],
            api_key_hint=credentials.mask(api_key) if api_key else previous["api_key_hint"],
            credential_changed=True,
        )
        try:
            if api_key:
                credentials.write(target, api_key)
            elif previous["api_key_ref"] == target:
                credentials.delete(target)
        except credentials.CredentialError:
            restored = store.update_model_profile(
                profile_id,
                **{field: previous[field] for field in _CONNECTION_FIELDS},
                api_key_ref=previous["api_key_ref"],
                api_key_hint=previous["api_key_hint"],
            )
            if previous["test_status"] != "untested":
                store.write_model_profile_test_result(
                    profile_id,
                    expected_updated_at=restored["updated_at"],
                    test_status=previous["test_status"],
                    test_detail=previous["test_detail"],
                    capabilities=previous["capabilities"],
                )
            raise
        if clear_api_key:
            profile = store.update_model_profile(profile_id, api_key_ref=None, api_key_hint=None)
        return profile


def delete_profile(store: LocalSqliteStore, profile_id: str) -> dict[str, Any] | None:
    with profile_lock:
        if store.get_model_profile(profile_id) is None:
            return None
        profile = store.begin_delete_model_profile(profile_id)
        try:
            target = credentials.model_target(profile_id)
            if profile["api_key_ref"] == target:
                credentials.delete(target)
            store.finalize_delete_model_profile(profile_id)
        except (credentials.CredentialError, sqlite3.Error):
            message = "模型档案清理未完成，请重试删除。"
            try:
                store.record_model_profile_deletion_error(profile_id, message)
            except sqlite3.Error:
                # The deletion marker was already committed before external cleanup.
                pass
            return {"profile_id": profile_id, "deletion_pending": True, "deletion_error": message}
        return None


def _context(profile: dict[str, Any]) -> ModelContext:
    key = None
    if profile["api_key_ref"]:
        target = credentials.model_target(profile["profile_id"])
        if profile["api_key_ref"] == target:
            key = credentials.read(target)
        if not key:
            raise StoreConflictError(
                "model_not_usable", "该档案的 API Key 不可读取，请重新保存并测试。",
                {"profile_id": profile["profile_id"]},
            )
    return ModelContext(**{field: profile[field] for field in SNAPSHOT_KEYS}, api_key=SecretStr(key) if key else None)


def test_profile(store: LocalSqliteStore, profile_id: str) -> dict[str, Any]:
    with profile_lock:
        profile = _require_profile(store, profile_id)
        try:
            context = _context(profile)
        except (StoreConflictError, credentials.CredentialError) as exc:
            context = None
            detail = {kind: {"ok": False, "message": exc.message} for kind in ("text", "streaming", "tools")}
    if context is not None:
        detail = probe_model(context)
    capabilities = {kind: result["ok"] for kind, result in detail.items()}
    status = "passed" if all(capabilities.values()) else "failed"
    with profile_lock:
        updated = store.write_model_profile_test_result(
            profile_id,
            expected_updated_at=profile["updated_at"],
            test_status=status,
            test_detail=detail,
            capabilities=capabilities,
        )
    return {"test_status": status, "test_detail": detail, "usable_for_agent": is_usable_for_agent(updated)}


def _resolve_model(
    store: LocalSqliteStore,
    project_id: str,
    thread_profile_id: str | None,
) -> tuple[dict[str, Any] | None, str]:
    if thread_profile_id is not None:
        return store.get_model_profile(thread_profile_id), "thread"
    project = store.get_project(project_id)
    if project is None:
        raise StoreNotFoundError("项目不存在。", details={"project_id": project_id})
    project_default = project["default_model_profile_id"]
    if project_default is not None:
        return store.get_model_profile(project_default), "project"
    global_default = store.get_default_model_profile_id()
    return (store.get_model_profile(global_default) if global_default else None), "global"


def resolved_model_payload(store: LocalSqliteStore, thread: dict[str, Any]) -> dict[str, str] | None:
    with profile_lock:
        profile, source = _resolve_model(store, thread["project_id"], thread["model_profile_id"])
        if profile is None:
            return None
        return {"profile_id": profile["profile_id"], "name": profile["name"], "model": profile["model"], "source": source}


def accept_run_with_model(
    store: LocalSqliteStore,
    *,
    project_id: str,
    thread_id: str | None = None,
    thread_model_profile_id: Any = UNSET,
    client_request_id: str,
    **run_fields: Any,
) -> tuple[dict[str, Any], ModelContext | None]:
    """Accept via the existing business transaction and return the credential separately.

    For a duplicate submission, reuse the stored run and leave its original
    in-memory context with the scheduler.
    """
    with profile_lock:
        existing = store.get_run_by_client_request_id(client_request_id.strip())
        if existing is None:
            thread = store.get_thread(thread_id) if thread_id else None
            if thread is not None:
                if thread["project_id"] != project_id:
                    raise StoreNotFoundError("该项目下没有此会话。")
                if thread_model_profile_id is UNSET:
                    selected = thread["model_profile_id"]
                else:
                    selected = thread_model_profile_id
            else:
                selected = None if thread_model_profile_id is UNSET else thread_model_profile_id
            profile, source = _resolve_model(store, project_id, selected)
            if profile is None or not is_usable_for_agent(profile):
                raise StoreConflictError("model_not_usable", "当前模型配置不可用于 Agent，请选择已通过测试的档案。", {"source": source})
            context = _context(profile)
            snapshot = context.snapshot()
        else:
            context = None
            snapshot = existing["model_snapshot"]
        accepted = store.accept_run(
            project_id=project_id,
            thread_id=thread_id,
            client_request_id=client_request_id,
            thread_model_profile_id=thread_model_profile_id,
            model_snapshot=snapshot,
            **run_fields,
        )
        return accepted, context
