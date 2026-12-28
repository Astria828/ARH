from __future__ import annotations

import json
import re
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from agent.store.errors import StoreConflictError, StoreNotFoundError, StoreValidationError


def utc_now() -> str:
    """统一使用 UTC 时间存储，避免本地时区变化影响排序和排查。"""

    return datetime.now(UTC).isoformat()


def _next_profile_updated_at(previous: str) -> str:
    previous_time = datetime.fromisoformat(previous)
    return max(datetime.now(UTC), previous_time + timedelta(microseconds=1)).isoformat()

UNSET: Any = object()

SETTING_DEFAULT_MODEL_PROFILE_ID = "default_model_profile_id"
ALLOWED_SETTING_KEYS = frozenset({SETTING_DEFAULT_MODEL_PROFILE_ID})
DEFAULT_PROTOCOL = "openai_chat_completions"
OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
ALLOWED_PROVIDERS = frozenset({"openai", "custom"})
ALLOWED_REQUEST_OPTION_KEYS = frozenset({"timeout_s", "max_tokens", "temperature"})
CAPABILITY_KEYS = ("text", "streaming", "tools", "images", "reasoning", "usage")
DEFAULT_CAPABILITIES: dict[str, bool] = {key: False for key in CAPABILITY_KEYS}
ACTIVE_RUN_STATUSES = ("queued", "running", "cancelling")
SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "secret",
        "token",
        "password",
        "openai_api_key",
        "deepseek_api_key",
        "gitee_token",
    }
)

_PROFILE_JSON_FIELDS = ("capabilities", "request_options", "test_detail")
_PROFILE_BOOL_FIELDS = ("enabled", "deletion_pending")


def _json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _reject_secrets(value: Any) -> None:
    if isinstance(value, dict):
        for key, nested in value.items():
            lowered = str(key).lower()
            if lowered in SECRET_FIELD_NAMES or lowered.endswith("_api_key"):
                raise StoreValidationError("不能把密钥写入业务库。")
            _reject_secrets(nested)
        return
    if isinstance(value, list):
        for item in value:
            _reject_secrets(item)
        return
    if isinstance(value, str) and value.startswith("sk-") and "..." not in value and len(value) > 16:
        raise StoreValidationError("不能把密钥正文写入业务库。")


def _require_text(value: str, *, field: str) -> str:
    text = value.strip()
    if not text:
        raise StoreValidationError(f"{field} 不能为空。")
    return text


_SECRET_TEXT = re.compile(r"sk-[A-Za-z0-9_\-]{8,}")
DELETION_ERROR_MAX_LEN = 500


def redact_deletion_error(error: str) -> str:
    """清理失败原因可以落库，但密钥正文必须先打码。"""

    text = " ".join(str(error).split())
    if not text:
        text = "清理失败"
    text = _SECRET_TEXT.sub("sk-...redacted", text)
    if len(text) > DELETION_ERROR_MAX_LEN:
        text = text[:DELETION_ERROR_MAX_LEN]
    return text


def _normalize_capabilities(value: dict[str, Any] | None) -> dict[str, bool]:
    capabilities = dict(DEFAULT_CAPABILITIES)
    if not value:
        return capabilities
    unknown = set(value) - set(CAPABILITY_KEYS)
    if unknown:
        raise StoreValidationError(f"不支持的模型能力字段：{sorted(unknown)}")
    for key in CAPABILITY_KEYS:
        if key in value:
            capabilities[key] = bool(value[key])
    return capabilities


def _normalize_request_options(value: dict[str, Any] | None) -> dict[str, Any]:
    if not value:
        return {}
    _reject_secrets(value)
    unknown = set(value) - ALLOWED_REQUEST_OPTION_KEYS
    if unknown:
        raise StoreValidationError("请求参数只支持 timeout_s、max_tokens 和 temperature。")
    options: dict[str, Any] = {}
    if "timeout_s" in value:
        timeout_s = value["timeout_s"]
        if type(timeout_s) not in (int, float) or not 0 < timeout_s <= sys.float_info.max:
            raise StoreValidationError("timeout_s 必须是正数。")
        options["timeout_s"] = float(timeout_s)
    if "max_tokens" in value:
        max_tokens = value["max_tokens"]
        if not isinstance(max_tokens, int) or isinstance(max_tokens, bool) or max_tokens <= 0:
            raise StoreValidationError("max_tokens 必须是正整数。")
        options["max_tokens"] = max_tokens
    if "temperature" in value:
        temperature = value["temperature"]
        if type(temperature) not in (int, float) or not -sys.float_info.max <= temperature <= sys.float_info.max:
            raise StoreValidationError("temperature 必须是数字。")
        options["temperature"] = float(temperature)
    return options


def _decode_profile_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    for field in _PROFILE_JSON_FIELDS:
        raw = data.get(field)
        data[field] = json.loads(raw) if raw else None
    if data.get("capabilities") is None:
        data["capabilities"] = dict(DEFAULT_CAPABILITIES)
    if data.get("request_options") is None:
        data["request_options"] = {}
    for field in _PROFILE_BOOL_FIELDS:
        data[field] = bool(data.get(field) or 0)
    data["has_api_key"] = bool(data.get("api_key_ref"))
    return data


def _decode_project_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _project_duplicate_conflict(existing: dict[str, Any]) -> StoreConflictError:
    """同一最终目录已登记。归档项目标明可恢复。"""

    restorable = existing["status"] == "archived"
    message = "该目录已归档为项目，请恢复原项目。" if restorable else "该目录已登记为项目。"
    return StoreConflictError(
        "project_path_duplicate",
        message,
        {
            "project_id": existing["project_id"],
            "status": existing["status"],
            "restorable": restorable,
        },
    )


class ConfigAccessMixin:
    """settings / model_profiles / projects 访问函数。路径规范化与凭据读写不在本层。"""

    _conn: sqlite3.Connection
    _lock: Any

    def set_setting(self, key: str, value: Any) -> None:
        key = _require_text(key, field="key")
        if key not in ALLOWED_SETTING_KEYS:
            raise StoreValidationError(f"不支持的设置项：{key}")
        _reject_secrets({key: value})
        _reject_secrets(value)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """,
                (key, _json_dump(value), utc_now()),
            )
            self._conn.commit()

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                return default
            return json.loads(row["value"])

    def get_default_model_profile_id(self) -> str | None:
        value = self.get_setting(SETTING_DEFAULT_MODEL_PROFILE_ID, None)
        if value is None or value == "":
            return None
        return str(value)

    def set_default_model_profile_id(self, profile_id: str | None) -> None:
        with self._lock:
            if profile_id is not None:
                self._require_usable_profile_reference(profile_id)
            self._upsert_setting_unlocked(SETTING_DEFAULT_MODEL_PROFILE_ID, profile_id)

    def create_model_profile(
        self,
        *,
        name: str,
        provider: str,
        model: str,
        base_url: str | None = None,
        protocol: str = DEFAULT_PROTOCOL,
        request_options: dict[str, Any] | None = None,
        api_key_ref: str | None = None,
        api_key_hint: str | None = None,
        profile_id: str | None = None,
    ) -> dict[str, Any]:
        name = _require_text(name, field="name")
        provider = _require_text(provider, field="provider")
        if provider not in ALLOWED_PROVIDERS:
            raise StoreValidationError("provider 只接受 openai 或 custom。")
        if protocol != DEFAULT_PROTOCOL:
            raise StoreValidationError("第一阶段只支持 openai_chat_completions。")
        model = _require_text(model, field="model")
        resolved_base_url = (base_url or "").strip()
        if not resolved_base_url:
            if provider == "openai":
                resolved_base_url = OPENAI_DEFAULT_BASE_URL
            else:
                raise StoreValidationError("custom provider 必须提供 base_url。")
        options = _normalize_request_options(request_options)
        ref = api_key_ref.strip() if api_key_ref else None
        hint = api_key_hint.strip() if api_key_hint else None
        if ref and ref.startswith("sk-"):
            raise StoreValidationError("api_key_ref 只能保存凭据引用，不能保存完整密钥。")
        if hint and hint.startswith("sk-") and "..." not in hint:
            raise StoreValidationError("api_key_hint 只能保存掩码，不能保存完整密钥。")
        new_id = profile_id or str(uuid4())
        now = utc_now()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO model_profiles (
                  profile_id, name, provider, protocol, base_url, model,
                  api_key_ref, api_key_hint, capabilities, request_options,
                  test_status, test_detail, enabled, deletion_pending, deletion_error,
                  created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'untested', NULL, 1, 0, NULL, ?, ?)
                """,
                (
                    new_id,
                    name,
                    provider,
                    protocol,
                    resolved_base_url,
                    model,
                    ref,
                    hint,
                    _json_dump(dict(DEFAULT_CAPABILITIES)),
                    _json_dump(options),
                    now,
                    now,
                ),
            )
            profile = self._fetch_model_profile(new_id)
            assert profile is not None
            return profile

    def get_model_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_model_profile(profile_id)

    def list_model_profiles(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM model_profiles ORDER BY updated_at DESC, created_at DESC"
            ).fetchall()
            return [_decode_profile_row(row) for row in rows]

    def update_model_profile(
        self,
        profile_id: str,
        *,
        name: str | None = None,
        provider: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        request_options: dict[str, Any] | None = None,
        api_key_ref: Any = UNSET,
        api_key_hint: Any = UNSET,
        credential_changed: bool = False,
    ) -> dict[str, Any]:
        with self._lock, self._conn:
            current = self._require_model_profile(profile_id, allow_pending=False)
            next_name = _require_text(name, field="name") if name is not None else current["name"]
            next_provider = current["provider"]
            if provider is not None:
                next_provider = _require_text(provider, field="provider")
                if next_provider not in ALLOWED_PROVIDERS:
                    raise StoreValidationError("provider 只接受 openai 或 custom。")
            next_model = _require_text(model, field="model") if model is not None else current["model"]
            next_base_url = current["base_url"]
            if base_url is not None:
                next_base_url = base_url.strip()
                if not next_base_url:
                    if next_provider == "openai":
                        next_base_url = OPENAI_DEFAULT_BASE_URL
                    else:
                        raise StoreValidationError("custom provider 必须提供 base_url。")
            next_options = (
                _normalize_request_options(request_options)
                if request_options is not None
                else current["request_options"]
            )
            if api_key_ref is UNSET:
                next_ref = current["api_key_ref"]
            elif api_key_ref is None:
                next_ref = None
            else:
                next_ref = str(api_key_ref).strip() or None
            if api_key_hint is UNSET:
                next_hint = current["api_key_hint"]
            elif api_key_hint is None:
                next_hint = None
            else:
                next_hint = str(api_key_hint).strip() or None
            if next_ref and next_ref.startswith("sk-"):
                raise StoreValidationError("api_key_ref 只能保存凭据引用，不能保存完整密钥。")
            if next_hint and next_hint.startswith("sk-") and "..." not in next_hint:
                raise StoreValidationError("api_key_hint 只能保存掩码，不能保存完整密钥。")

            connection_changed = (
                next_provider != current["provider"]
                or next_base_url != current["base_url"]
                or next_model != current["model"]
                or next_ref != current["api_key_ref"]
                or next_hint != current["api_key_hint"]
                or next_options != current["request_options"]
                or credential_changed
            )
            test_status = "untested" if connection_changed else current["test_status"]
            capabilities = dict(DEFAULT_CAPABILITIES) if connection_changed else current["capabilities"]
            test_detail = None if connection_changed else current["test_detail"]
            now = _next_profile_updated_at(current["updated_at"])
            self._conn.execute(
                """
                UPDATE model_profiles
                SET name=?, provider=?, base_url=?, model=?,
                    api_key_ref=?, api_key_hint=?,
                    capabilities=?, request_options=?,
                    test_status=?, test_detail=?, updated_at=?
                WHERE profile_id=?
                """,
                (
                    next_name,
                    next_provider,
                    next_base_url,
                    next_model,
                    next_ref,
                    next_hint,
                    _json_dump(capabilities),
                    _json_dump(next_options),
                    test_status,
                    None if test_detail is None else _json_dump(test_detail),
                    now,
                    profile_id,
                ),
            )
            profile = self._fetch_model_profile(profile_id)
            assert profile is not None
            return profile

    def copy_model_profile(self, profile_id: str, *, name: str | None = None) -> dict[str, Any]:
        with self._lock:
            source = self._require_model_profile(profile_id, allow_pending=False)
        copy_name = name.strip() if name else f"{source['name']} 副本"
        return self.create_model_profile(
            name=copy_name,
            provider=source["provider"],
            model=source["model"],
            base_url=source["base_url"],
            protocol=source["protocol"],
            request_options=source["request_options"],
        )

    def write_model_profile_test_result(
        self,
        profile_id: str,
        *,
        expected_updated_at: str,
        test_status: str,
        test_detail: dict[str, Any],
        capabilities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if test_status not in {"passed", "failed"}:
            raise StoreValidationError("test_status 只能是 passed 或 failed。")
        _reject_secrets(test_detail)
        normalized = _normalize_capabilities(capabilities)
        if test_status == "passed":
            if not all(normalized[key] for key in ("text", "streaming", "tools")):
                raise StoreValidationError("passed 要求文本、流式和工具调用均可用。")
        else:
            for key in ("text", "streaming", "tools"):
                if not test_detail.get(key, {}).get("ok"):
                    normalized[key] = False
        with self._lock, self._conn:
            current = self._require_model_profile(profile_id, allow_pending=False)
            if current["updated_at"] != expected_updated_at:
                raise StoreConflictError("invalid_request", "测试结果已过期，未写回档案。")
            now = _next_profile_updated_at(current["updated_at"])
            self._conn.execute(
                """
                UPDATE model_profiles
                SET test_status=?, test_detail=?, capabilities=?, updated_at=?
                WHERE profile_id=?
                """,
                (test_status, _json_dump(test_detail), _json_dump(normalized), now, profile_id),
            )
            profile = self._fetch_model_profile(profile_id)
            assert profile is not None
            return profile

    def list_model_profile_references(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            self._require_model_profile(profile_id, allow_pending=True)
            return self._model_profile_references(profile_id)

    def begin_delete_model_profile(self, profile_id: str) -> dict[str, Any]:
        with self._lock, self._conn:
            current = self._require_model_profile(profile_id, allow_pending=True)
            if current["deletion_pending"]:
                return current
            refs = self._model_profile_references(profile_id)
            if refs["active_run_ids"]:
                raise StoreConflictError(
                    "model_in_use",
                    "该档案正在被活动运行使用，无法删除。",
                    refs,
                )
            if refs["global_default"] or refs["project_ids"] or refs["thread_ids"]:
                raise StoreConflictError(
                    "model_in_use",
                    "该档案仍被默认配置引用，请先改绑。",
                    refs,
                )
            now = utc_now()
            self._conn.execute(
                """
                UPDATE model_profiles
                SET deletion_pending=1, deletion_error=NULL, updated_at=?
                WHERE profile_id=?
                """,
                (now, profile_id),
            )
            profile = self._fetch_model_profile(profile_id)
            assert profile is not None
            return profile

    def finalize_delete_model_profile(self, profile_id: str) -> bool:
        with self._lock, self._conn:
            current = self._fetch_model_profile(profile_id)
            if current is None:
                return False
            if not current["deletion_pending"]:
                raise StoreValidationError("只能删除已标记删除的模型档案。")
            self._conn.execute("DELETE FROM model_profiles WHERE profile_id=?", (profile_id,))
            return True

    def record_model_profile_deletion_error(self, profile_id: str, error: str) -> dict[str, Any]:
        """凭据清理失败时保留删除标记，并写下脱敏后的原因，供下次重试。"""

        message = redact_deletion_error(error)
        with self._lock, self._conn:
            current = self._require_model_profile(profile_id, allow_pending=True)
            if not current["deletion_pending"]:
                raise StoreValidationError("只能为已标记删除的模型档案记录清理错误。")
            self._conn.execute(
                """
                UPDATE model_profiles
                SET deletion_error=?, updated_at=?
                WHERE profile_id=?
                """,
                (message, utc_now(), profile_id),
            )
            profile = self._fetch_model_profile(profile_id)
            assert profile is not None
            return profile

    def insert_project(
        self,
        *,
        name: str,
        root_path: str,
        root_path_key: str,
        project_id: str | None = None,
        default_model_profile_id: str | None = None,
    ) -> dict[str, Any]:
        name = _require_text(name, field="name")
        root_path = _require_text(root_path, field="root_path")
        root_path_key = _require_text(root_path_key, field="root_path_key")
        new_id = project_id or str(uuid4())
        now = utc_now()
        with self._lock:
            existing = self._fetch_project_by_root_path_key(root_path_key)
            if existing is not None:
                raise _project_duplicate_conflict(existing)
            if default_model_profile_id is not None:
                self._require_usable_profile_reference(default_model_profile_id)
            self._write_project_path(
                """
                INSERT INTO projects (
                  project_id, name, root_path, root_path_key, status,
                  default_model_profile_id, created_at, updated_at, archived_at
                ) VALUES (?, ?, ?, ?, 'active', ?, ?, ?, NULL)
                """,
                (new_id, name, root_path, root_path_key, default_model_profile_id, now, now),
                root_path_key,
            )
            project = self._fetch_project(new_id)
            assert project is not None
            return project

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_project(project_id)

    def get_project_by_root_path_key(self, root_path_key: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_project_by_root_path_key(root_path_key)

    def list_projects(self, *, status: str = "active") -> list[dict[str, Any]]:
        if status not in {"active", "archived", "all"}:
            raise StoreValidationError("status 只接受 active、archived 或 all。")
        with self._lock:
            if status == "all":
                rows = self._conn.execute(
                    "SELECT * FROM projects ORDER BY updated_at DESC"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM projects WHERE status=? ORDER BY updated_at DESC",
                    (status,),
                ).fetchall()
            return [_decode_project_row(row) for row in rows]

    def update_project(
        self,
        project_id: str,
        *,
        name: str | None = None,
        default_model_profile_id: Any = UNSET,
    ) -> dict[str, Any]:
        with self._lock:
            current = self._require_project(project_id)
            next_name = current["name"] if name is None else _require_text(name, field="name")
            next_default = current["default_model_profile_id"]
            if default_model_profile_id is not UNSET:
                if default_model_profile_id is None:
                    next_default = None
                else:
                    next_default = _require_text(str(default_model_profile_id), field="default_model_profile_id")
                    self._require_usable_profile_reference(next_default)
            self._conn.execute(
                """
                UPDATE projects
                SET name=?, default_model_profile_id=?, updated_at=?
                WHERE project_id=?
                """,
                (next_name, next_default, utc_now(), project_id),
            )
            self._conn.commit()
            project = self._fetch_project(project_id)
            assert project is not None
            return project

    def relink_project(self, project_id: str, *, root_path: str, root_path_key: str) -> dict[str, Any]:
        root_path = _require_text(root_path, field="root_path")
        root_path_key = _require_text(root_path_key, field="root_path_key")
        with self._lock:
            self._require_project(project_id)
            self._reject_if_project_busy(project_id)
            other = self._fetch_project_by_root_path_key(root_path_key)
            if other is not None and other["project_id"] != project_id:
                raise _project_duplicate_conflict(other)
            self._write_project_path(
                """
                UPDATE projects
                SET root_path=?, root_path_key=?, updated_at=?
                WHERE project_id=?
                """,
                (root_path, root_path_key, utc_now(), project_id),
                root_path_key,
                ignore_project_id=project_id,
            )
            project = self._fetch_project(project_id)
            assert project is not None
            return project

    def archive_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            current = self._require_project(project_id)
            if current["status"] == "archived":
                return current
            self._reject_if_project_busy(project_id)
            now = utc_now()
            self._conn.execute(
                """
                UPDATE projects
                SET status='archived', archived_at=?, updated_at=?
                WHERE project_id=?
                """,
                (now, now, project_id),
            )
            self._conn.commit()
            project = self._fetch_project(project_id)
            assert project is not None
            return project

    def restore_project(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            current = self._require_project(project_id)
            if current["status"] == "active":
                return current
            now = utc_now()
            self._conn.execute(
                """
                UPDATE projects
                SET status='active', archived_at=NULL, updated_at=?
                WHERE project_id=?
                """,
                (now, project_id),
            )
            self._conn.commit()
            project = self._fetch_project(project_id)
            assert project is not None
            return project

    def list_project_permissions(self, project_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._require_project(project_id)
        return []

    def _upsert_setting_unlocked(self, key: str, value: Any) -> None:
        self._conn.execute(
            """
            INSERT INTO settings (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, _json_dump(value), utc_now()),
        )
        self._conn.commit()

    def _fetch_model_profile(self, profile_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM model_profiles WHERE profile_id=?",
            (profile_id,),
        ).fetchone()
        return _decode_profile_row(row) if row is not None else None

    def _require_model_profile(self, profile_id: str, *, allow_pending: bool) -> dict[str, Any]:
        profile = self._fetch_model_profile(profile_id)
        if profile is None:
            raise StoreNotFoundError("模型档案不存在。", details={"profile_id": profile_id})
        if profile["deletion_pending"] and not allow_pending:
            raise StoreConflictError("deletion_pending", "该模型档案正在删除中。", {"profile_id": profile_id})
        return profile

    def _require_usable_profile_reference(self, profile_id: str) -> dict[str, Any]:
        return self._require_model_profile(profile_id, allow_pending=False)

    def _model_profile_references(self, profile_id: str) -> dict[str, Any]:
        setting = self._conn.execute(
            "SELECT value FROM settings WHERE key=?",
            (SETTING_DEFAULT_MODEL_PROFILE_ID,),
        ).fetchone()
        global_default = False
        if setting is not None:
            stored = json.loads(setting["value"])
            global_default = stored == profile_id
        project_ids = [
            str(row["project_id"])
            for row in self._conn.execute(
                "SELECT project_id FROM projects WHERE default_model_profile_id=? ORDER BY project_id",
                (profile_id,),
            ).fetchall()
        ]
        thread_ids = [
            str(row["thread_id"])
            for row in self._conn.execute(
                "SELECT thread_id FROM threads WHERE model_profile_id=? ORDER BY thread_id",
                (profile_id,),
            ).fetchall()
        ]
        active_run_ids = [
            str(row["run_id"])
            for row in self._conn.execute(
                """
                SELECT run_id FROM runs
                WHERE model_profile_id=?
                  AND status IN ('queued', 'running', 'cancelling')
                ORDER BY run_id
                """,
                (profile_id,),
            ).fetchall()
        ]
        return {
            "global_default": global_default,
            "project_ids": project_ids,
            "thread_ids": thread_ids,
            "active_run_ids": active_run_ids,
        }

    def _write_project_path(
        self,
        sql: str,
        params: tuple[Any, ...],
        root_path_key: str,
        *,
        ignore_project_id: str | None = None,
    ) -> None:
        """写入项目路径。并发撞上唯一索引时转成 project_path_duplicate。"""

        try:
            self._conn.execute(sql, params)
            self._conn.commit()
        except sqlite3.IntegrityError as exc:
            if self._conn.in_transaction:
                self._conn.rollback()
            if "root_path_key" not in str(exc):
                raise
            existing = self._fetch_project_by_root_path_key(root_path_key)
            if existing is None or existing["project_id"] == ignore_project_id:
                raise
            raise _project_duplicate_conflict(existing) from exc

    def _fetch_project(self, project_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE project_id=?",
            (project_id,),
        ).fetchone()
        return _decode_project_row(row) if row is not None else None

    def _fetch_project_by_root_path_key(self, root_path_key: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM projects WHERE root_path_key=?",
            (root_path_key,),
        ).fetchone()
        return _decode_project_row(row) if row is not None else None

    def _require_project(self, project_id: str) -> dict[str, Any]:
        project = self._fetch_project(project_id)
        if project is None:
            raise StoreNotFoundError("项目不存在。", details={"project_id": project_id})
        return project

    def _reject_if_project_busy(self, project_id: str) -> None:
        row = self._conn.execute(
            """
            SELECT run_id FROM runs
            WHERE project_id=?
              AND status IN ('queued', 'running', 'cancelling')
            LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        if row is not None:
            raise StoreConflictError(
                "project_busy",
                "项目正在运行任务，无法归档或重新绑定。",
                {"project_id": project_id, "run_id": str(row["run_id"])},
            )
