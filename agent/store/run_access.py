from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from agent.store.config_access import (
    ACTIVE_RUN_STATUSES,
    UNSET,
    _json_dump,
    _normalize_capabilities,
    _normalize_request_options,
    _reject_secrets,
    _require_text,
    redact_deletion_error,
    utc_now,
)
from agent.store.errors import StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.event_access import (
    MESSAGE_BODY_MAX_BYTES,
    STEP_ACCEPTED,
    STEP_DIFF,
    STEP_RUN,
    STEP_TERMINAL,
    message_step_id,
    utf8_size,
)

TASK_KINDS = frozenset({"qa", "inspect", "analysis", "planning", "coding", "review", "sync"})
WRITE_TASK_KINDS = frozenset({"coding", "sync"})
RUN_STATUSES = frozenset(
    {"queued", "running", "cancelling", "completed", "failed", "cancelled", "interrupted"}
)
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
CONTINUE_ELIGIBLE_STATUSES = frozenset({"interrupted", "failed", "cancelled"})
ALLOWED_RUN_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "cancelled", "interrupted"}),
    "running": frozenset({"cancelling", "completed", "failed", "interrupted"}),
    "cancelling": frozenset({"cancelled", "interrupted"}),
}
SNAPSHOT_KEYS = (
    "profile_id",
    "name",
    "provider",
    "protocol",
    "base_url",
    "model",
    "capabilities",
    "request_options",
)
TITLE_MAX_LEN = 80
INTERRUPTED_QUEUED_NOTE = "尚未执行"
INTERRUPTED_RUN_NOTE = "中断，结果待核查"


def permission_mode_for_task_kind(task_kind: str) -> str:
    if task_kind not in TASK_KINDS:
        raise StoreValidationError(f"不支持的任务类型：{task_kind}")
    return "write" if task_kind in WRITE_TASK_KINDS else "read"


def _title_from_prompt(prompt: str) -> str:
    line = prompt.strip().splitlines()[0].strip()
    if len(line) <= TITLE_MAX_LEN:
        return line
    return line[:TITLE_MAX_LEN].rstrip() + "…"


def is_usable_for_agent(profile: dict[str, Any]) -> bool:
    capabilities = profile.get("capabilities") or {}
    return (
        not profile.get("deletion_pending")
        and profile.get("enabled", True)
        and profile.get("test_status") == "passed"
        and bool(capabilities.get("text"))
        and bool(capabilities.get("streaming"))
        and bool(capabilities.get("tools"))
    )


def _normalize_model_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(snapshot, dict):
        raise StoreValidationError("model_snapshot 必须是对象。")
    _reject_secrets(snapshot)
    missing = [key for key in SNAPSHOT_KEYS if key not in snapshot]
    if missing:
        raise StoreValidationError(f"model_snapshot 缺少字段：{missing}")
    capabilities = snapshot["capabilities"]
    request_options = snapshot["request_options"]
    if not isinstance(capabilities, dict) or not isinstance(request_options, dict):
        raise StoreValidationError("model_snapshot 的 capabilities 与 request_options 必须是对象。")
    return {
        "profile_id": _require_text(str(snapshot["profile_id"]), field="profile_id"),
        "name": _require_text(str(snapshot["name"]), field="name"),
        "provider": _require_text(str(snapshot["provider"]), field="provider"),
        "protocol": _require_text(str(snapshot["protocol"]), field="protocol"),
        "base_url": _require_text(str(snapshot["base_url"]), field="base_url"),
        "model": _require_text(str(snapshot["model"]), field="model"),
        "capabilities": _normalize_capabilities(capabilities),
        "request_options": _normalize_request_options(request_options),
    }


def _decode_thread_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["deletion_pending"] = bool(data.get("deletion_pending") or 0)
    return data


def _decode_run_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw_snapshot = data.get("model_snapshot")
    data["model_snapshot"] = json.loads(raw_snapshot) if raw_snapshot else {}
    return data


class RunAccessMixin:
    """threads / runs 访问函数。不写 run_events，不实现排队与取消执行。"""

    _conn: sqlite3.Connection
    _lock: Any

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_thread(thread_id)

    def list_threads(self, *, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        _require_text(project_id, field="project_id")
        if limit <= 0:
            raise StoreValidationError("limit 必须为正整数。")
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM threads
                WHERE project_id=?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (project_id, limit),
            ).fetchall()
            return [_decode_thread_row(row) for row in rows]

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_run(run_id)

    def get_run_by_client_request_id(self, client_request_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_run_by_client_request_id(client_request_id)

    def get_latest_run(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_latest_run(thread_id)

    def get_active_run(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_active_run(thread_id)

    def list_runs(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            self._require_thread(thread_id)
            rows = self._conn.execute(
                "SELECT * FROM runs WHERE thread_id=? ORDER BY created_at ASC",
                (thread_id,),
            ).fetchall()
            return [_decode_run_row(row) for row in rows]

    def update_thread_model_profile(self, thread_id: str, model_profile_id: Any = UNSET) -> dict[str, Any]:
        with self._lock:
            thread = self._require_thread(thread_id)
            if thread["deletion_pending"]:
                raise StoreConflictError("deletion_pending", "会话正在删除中。", {"thread_id": thread_id})
            if self._fetch_active_run(thread_id) is not None:
                raise StoreConflictError("thread_busy", "当前会话已有活动运行。", {"thread_id": thread_id})
            if model_profile_id is UNSET:
                return thread
            next_profile_id = None
            if model_profile_id is not None:
                next_profile_id = _require_text(model_profile_id, field="model_profile_id")
                self._require_usable_profile_reference(next_profile_id)
            self._conn.execute(
                """
                UPDATE threads
                SET model_profile_id=?, updated_at=?
                WHERE thread_id=?
                """,
                (next_profile_id, utc_now(), thread_id),
            )
            self._conn.commit()
            updated = self._fetch_thread(thread_id)
            assert updated is not None
            return updated

    def begin_delete_thread(self, thread_id: str) -> dict[str, Any]:
        with self._lock:
            thread = self._require_thread(thread_id)
            if thread["deletion_pending"]:
                return thread
            if self._fetch_active_run(thread_id) is not None:
                raise StoreConflictError("thread_busy", "当前会话已有活动运行。", {"thread_id": thread_id})
            now = utc_now()
            self._conn.execute(
                """
                UPDATE threads
                SET deletion_pending=1, deletion_error=NULL, updated_at=?
                WHERE thread_id=?
                """,
                (now, thread_id),
            )
            self._conn.commit()
            updated = self._fetch_thread(thread_id)
            assert updated is not None
            return updated

    def accept_run(
        self,
        *,
        project_id: str,
        prompt: str,
        client_request_id: str,
        task_kind: str,
        model_snapshot: dict[str, Any],
        thread_id: str | None = None,
        run_id: str | None = None,
        parent_run_id: str | None = None,
        status: str = "running",
        queued_reason: str | None = None,
        permission_mode: str | None = None,
        thread_model_profile_id: Any = UNSET,
    ) -> dict[str, Any]:
        trimmed_prompt = (prompt or "").strip()
        if not trimmed_prompt:
            raise StoreValidationError("内容不能为空。", code="empty_content")
        if utf8_size(trimmed_prompt) > MESSAGE_BODY_MAX_BYTES:
            raise StoreValidationError("输入过长。")
        client_request_id = _require_text(client_request_id, field="client_request_id")
        project_id = _require_text(project_id, field="project_id")
        task_kind = _require_text(task_kind, field="task_kind")
        derived_mode = permission_mode_for_task_kind(task_kind)
        if permission_mode is None:
            permission_mode = derived_mode
        elif permission_mode != derived_mode:
            raise StoreValidationError(
                f"任务类型 {task_kind} 的权限模式必须是 {derived_mode}。",
                details={"task_kind": task_kind, "permission_mode": permission_mode},
            )
        if status not in {"queued", "running"}:
            raise StoreValidationError("新运行只能以 queued 或 running 接受。")
        if status != "queued":
            queued_reason = None
        snapshot = _normalize_model_snapshot(model_snapshot)

        with self._lock:
            existing = self._fetch_run_by_client_request_id(client_request_id)
            if existing is not None:
                return self._idempotent_accept(
                    existing,
                    project_id=project_id,
                    thread_id=thread_id,
                    prompt=trimmed_prompt,
                    parent_run_id=parent_run_id,
                )

            created_thread = False
            thread: dict[str, Any] | None = self._fetch_thread(thread_id) if thread_id else None
            if thread is not None:
                project_id = thread["project_id"]
            project = self._require_project(project_id)
            if project["status"] != "active":
                raise StoreConflictError("project_archived", "项目已归档，不能接受新运行。", {"project_id": project_id})

            if thread is None:
                created_thread = True
                thread_id = thread_id or str(uuid4())
                next_thread_model = None
                if thread_model_profile_id is not UNSET and thread_model_profile_id is not None:
                    next_thread_model = _require_text(str(thread_model_profile_id), field="model_profile_id")
                    self._require_usable_profile_reference(next_thread_model)
            else:
                if thread["deletion_pending"]:
                    raise StoreConflictError("deletion_pending", "会话正在删除中。", {"thread_id": thread_id})
                thread_id = thread["thread_id"]
                if self._fetch_active_run(thread_id) is not None:
                    raise StoreConflictError("thread_busy", "当前会话已有活动运行。", {"thread_id": thread_id})
                next_thread_model = thread["model_profile_id"]
                if thread_model_profile_id is not UNSET:
                    if thread_model_profile_id is None:
                        next_thread_model = None
                    else:
                        next_thread_model = _require_text(str(thread_model_profile_id), field="model_profile_id")
                        self._require_usable_profile_reference(next_thread_model)

            if parent_run_id:
                self._require_continue_parent(thread_id=thread_id, parent_run_id=parent_run_id, created_thread=created_thread)

            profile = self._fetch_model_profile(snapshot["profile_id"])
            if profile is None:
                raise StoreNotFoundError("模型档案不存在。", details={"profile_id": snapshot["profile_id"]})
            if profile["deletion_pending"]:
                raise StoreConflictError(
                    "deletion_pending",
                    "该模型档案正在删除中。",
                    {"profile_id": snapshot["profile_id"]},
                )
            if not is_usable_for_agent(profile):
                raise StoreConflictError(
                    "model_not_usable",
                    "当前模型配置不可用于 Agent。",
                    {"profile_id": snapshot["profile_id"]},
                )

            now = utc_now()
            run_id = run_id or str(uuid4())
            started_at = now if status == "running" else None
            user_message_id = str(uuid4())
            try:
                if created_thread:
                    self._conn.execute(
                        """
                        INSERT INTO threads (
                          thread_id, project_id, title, first_prompt, model_profile_id,
                          latest_run_id, latest_run_status, deletion_pending, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (
                            thread_id,
                            project_id,
                            _title_from_prompt(trimmed_prompt),
                            trimmed_prompt,
                            next_thread_model,
                            run_id,
                            status,
                            now,
                            now,
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE threads
                        SET model_profile_id=?, latest_run_id=?, latest_run_status=?, updated_at=?
                        WHERE thread_id=?
                        """,
                        (next_thread_model, run_id, status, now, thread_id),
                    )
                self._conn.execute(
                    """
                    INSERT INTO runs (
                      run_id, project_id, thread_id, parent_run_id, client_request_id,
                      status, task_kind, permission_mode, prompt, model_profile_id,
                      model_snapshot, queued_reason, error, last_seq,
                      created_at, started_at, finished_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, NULL, ?)
                    """,
                    (
                        run_id,
                        project_id,
                        thread_id,
                        parent_run_id,
                        client_request_id,
                        status,
                        task_kind,
                        permission_mode,
                        trimmed_prompt,
                        snapshot["profile_id"],
                        _json_dump(snapshot),
                        queued_reason,
                        now,
                        started_at,
                        now,
                    ),
                )
                events = self._write_accept_events_unlocked(
                    run_id=run_id,
                    status=status,
                    task_kind=task_kind,
                    permission_mode=permission_mode,
                    queued_reason=queued_reason,
                    snapshot=snapshot,
                    prompt=trimmed_prompt,
                    user_message_id=user_message_id,
                    created_at=now,
                )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            self._flush_event_notifications()
            thread = self._fetch_thread(thread_id)
            run = self._fetch_run(run_id)
            assert thread is not None and run is not None
            return {
                "thread": thread,
                "run": run,
                "created_thread": created_thread,
                "events": events,
                "user_message_id": user_message_id,
            }

    def update_run_status(
        self,
        run_id: str,
        status: str,
        *,
        queued_reason: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        if status not in RUN_STATUSES:
            raise StoreValidationError(f"不支持的运行状态：{status}")
        if error:
            _reject_secrets(error)
        with self._lock:
            try:
                current = self._fetch_run(run_id)
                if current is None:
                    raise StoreNotFoundError("运行不存在。", details={"run_id": run_id})
                self._transition_run_unlocked(
                    current,
                    status,
                    queued_reason=queued_reason,
                    error=error,
                )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            self._flush_event_notifications()
            updated = self._fetch_run(run_id)
            assert updated is not None
            return updated

    def interrupt_leftover_runs(self) -> list[str]:
        """把上次进程留下的活动运行标为 interrupted，并收口未结束工具。

        进程是否仍存活由后续运行管理确认。这里只修复业务库：排队任务注明尚未执行，
        已开始的运行注明结果待核查，未完成正文保持 complete=false。
        """

        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_id
                FROM runs
                WHERE status IN ('queued', 'running', 'cancelling')
                ORDER BY created_at ASC
                """
            ).fetchall()
            run_ids = [str(row["run_id"]) for row in rows]
        interrupted: list[str] = []
        for run_id in run_ids:
            if self._interrupt_run(run_id):
                interrupted.append(run_id)
        return interrupted

    def list_deletion_pending_threads(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM threads
                WHERE deletion_pending=1
                ORDER BY updated_at ASC
                """
            ).fetchall()
            return [_decode_thread_row(row) for row in rows]

    def list_thread_run_ids(self, thread_id: str) -> list[str]:
        with self._lock:
            self._require_thread(thread_id)
            rows = self._conn.execute(
                """
                SELECT run_id FROM runs
                WHERE thread_id=?
                ORDER BY created_at ASC
                """,
                (thread_id,),
            ).fetchall()
            return [str(row["run_id"]) for row in rows]

    def record_thread_deletion_error(self, thread_id: str, error: str) -> dict[str, Any]:
        """外部资源清理失败时保留删除标记，并写下脱敏后的原因。"""

        message = redact_deletion_error(error)
        with self._lock:
            current = self._require_thread(thread_id)
            if not current["deletion_pending"]:
                raise StoreValidationError("只能为已标记删除的会话记录清理错误。")
            self._conn.execute(
                """
                UPDATE threads
                SET deletion_error=?, updated_at=?
                WHERE thread_id=?
                """,
                (message, utc_now(), thread_id),
            )
            self._conn.commit()
            thread = self._fetch_thread(thread_id)
            assert thread is not None
            return thread

    def finalize_delete_thread(self, thread_id: str) -> bool:
        """外部资源已清理后，删除会话及其级联的运行、事件、方案、审查和变更集。"""

        with self._lock:
            current = self._fetch_thread(thread_id)
            if current is None:
                return False
            if not current["deletion_pending"]:
                raise StoreValidationError("只能删除已标记删除的会话。")
            if self._fetch_active_run(thread_id) is not None:
                raise StoreConflictError(
                    "thread_busy",
                    "当前会话已有活动运行。",
                    {"thread_id": thread_id},
                )
            self._conn.execute("DELETE FROM threads WHERE thread_id=?", (thread_id,))
            self._conn.commit()
            return True

    def _transition_run_unlocked(
        self,
        current: dict[str, Any],
        status: str,
        *,
        queued_reason: str | None = None,
        error: str | None = None,
    ) -> None:
        if status not in RUN_STATUSES:
            raise StoreValidationError(f"不支持的运行状态：{status}")
        if error:
            _reject_secrets(error)
        if status != current["status"]:
            allowed = ALLOWED_RUN_TRANSITIONS.get(current["status"], frozenset())
            if status not in allowed:
                raise StoreValidationError(
                    f"不能从 {current['status']} 转到 {status}。",
                    details={"run_id": current["run_id"], "from": current["status"], "to": status},
                )
        now = utc_now()
        started_at = current["started_at"]
        finished_at = current["finished_at"]
        next_reason = queued_reason if status == "queued" else None
        next_error = current["error"] if error is None else error
        if status == "running" and not started_at:
            started_at = now
        if status in TERMINAL_RUN_STATUSES and not finished_at:
            finished_at = now
        run_id = current["run_id"]
        self._conn.execute(
            """
            UPDATE runs
            SET status=?, queued_reason=?, error=?, started_at=?, finished_at=?, updated_at=?
            WHERE run_id=?
            """,
            (status, next_reason, next_error, started_at, finished_at, now, run_id),
        )
        self._conn.execute(
            """
            UPDATE threads
            SET latest_run_status=?, updated_at=?
            WHERE thread_id=? AND latest_run_id=?
            """,
            (status, now, current["thread_id"], run_id),
        )
        self._upsert_run_event_unlocked(
            run_id,
            step_id=STEP_RUN,
            kind="run_status",
            payload={"status": status, "queued_reason": next_reason, "error": next_error},
            status=status,
        )
        if status in TERMINAL_RUN_STATUSES:
            self._upsert_run_event_unlocked(
                run_id,
                step_id=STEP_TERMINAL,
                kind="run_terminal",
                payload={"status": status, "error": next_error},
                status=status,
            )

    def _interrupt_run(self, run_id: str) -> bool:
        with self._lock:
            try:
                current = self._fetch_run(run_id)
                if current is None or current["status"] not in ACTIVE_RUN_STATUSES:
                    return False
                note = INTERRUPTED_QUEUED_NOTE if current["status"] == "queued" else INTERRUPTED_RUN_NOTE
                self._fail_open_tools_unlocked(run_id, INTERRUPTED_RUN_NOTE)
                changed = self._conn.execute(
                    "UPDATE change_sets SET status='failed', coverage_note=?, updated_at=? WHERE run_id=? AND status='pending'",
                    ("运行中断，无法确认完整的变更集。", utc_now(), run_id),
                )
                if changed.rowcount:
                    self._upsert_run_event_unlocked(
                        run_id, step_id=STEP_DIFF, kind="diff_summary",
                        payload={"change_set_status": "failed", "file_count": 0, "additions": 0, "deletions": 0},
                    )
                self._transition_run_unlocked(current, "interrupted", error=note)
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            self._flush_event_notifications()
            return True

    def _fail_open_tools_unlocked(self, run_id: str, note: str) -> None:
        rows = self._conn.execute(
            """
            SELECT step_id, payload, kind
            FROM run_events
            WHERE run_id=?
              AND (step_id LIKE 'tool:%' OR step_id LIKE 'subagent:%')
              AND (status IS NULL OR status IN ('pending', 'running'))
            """,
            (run_id,),
        ).fetchall()
        for row in rows:
            payload = json.loads(row["payload"]) if row["payload"] else {}
            if not isinstance(payload, dict):
                payload = {}
            output = str(payload.get("output") or "")
            if note not in output:
                output = f"{output}\n{note}".strip() if output else note
            result_unknown = payload.get("name") in {"open_github_pull_request", "publish_github_pr_comment"}
            self._upsert_run_event_unlocked(
                run_id,
                step_id=str(row["step_id"]),
                kind="subagent_status" if row["kind"] == "subagent_status" else "tool_end",
                payload={"output": output, "result_unknown": result_unknown},
                status="failed",
                title=note,
            )

    def _idempotent_accept(
        self,
        existing: dict[str, Any],
        *,
        project_id: str,
        thread_id: str | None,
        prompt: str,
        parent_run_id: str | None,
    ) -> dict[str, Any]:
        same_prompt = existing["prompt"] == prompt and (existing["parent_run_id"] or None) == parent_run_id
        if thread_id:
            same_target = existing["thread_id"] == thread_id
        else:
            same_target = existing["project_id"] == project_id
        if not same_prompt or not same_target:
            raise StoreConflictError(
                "idempotency_mismatch",
                "相同的 client_request_id 与已接受请求不一致。",
                {"run_id": existing["run_id"], "thread_id": existing["thread_id"]},
            )
        thread = self._fetch_thread(existing["thread_id"])
        assert thread is not None
        snapshot = self.get_run_event_snapshot(existing["run_id"], after_seq=0)
        user_message_id = None
        for event in snapshot["events"]:
            if event["kind"] == "user_message":
                user_message_id = event.get("message_id")
                break
        return {
            "thread": thread,
            "run": existing,
            "created_thread": False,
            "events": snapshot["events"],
            "user_message_id": user_message_id,
        }

    def _write_accept_events_unlocked(
        self,
        *,
        run_id: str,
        status: str,
        task_kind: str,
        permission_mode: str,
        queued_reason: str | None,
        snapshot: dict[str, Any],
        prompt: str,
        user_message_id: str,
        created_at: str,
    ) -> list[dict[str, Any]]:
        accepted = self._upsert_run_event_unlocked(
            run_id,
            step_id=STEP_ACCEPTED,
            kind="run_accepted",
            payload={
                "status": status,
                "task_kind": task_kind,
                "permission_mode": permission_mode,
                "queued_reason": queued_reason,
                "model_snapshot": {
                    "profile_id": snapshot["profile_id"],
                    "name": snapshot["name"],
                    "provider": snapshot["provider"],
                    "protocol": snapshot["protocol"],
                    "model": snapshot["model"],
                },
            },
            status=status,
            title="已接受运行",
        )
        user_message = self._upsert_run_event_unlocked(
            run_id,
            step_id=message_step_id(user_message_id),
            kind="user_message",
            payload={
                "message_id": user_message_id,
                "message_index": 0,
                "author": "user",
                "content": prompt,
                "created_at": created_at,
                "complete": True,
                "mode": "replace",
            },
            status=None,
            title=None,
        )
        run_status = self._upsert_run_event_unlocked(
            run_id,
            step_id=STEP_RUN,
            kind="run_status",
            payload={"status": status, "queued_reason": queued_reason, "error": None},
            status=status,
        )
        return [accepted, user_message, run_status]

    def _require_continue_parent(self, *, thread_id: str, parent_run_id: str, created_thread: bool) -> None:
        if created_thread:
            raise StoreValidationError("继续任务必须在已有会话上进行。")
        parent = self._fetch_run(parent_run_id)
        if parent is None:
            raise StoreNotFoundError("要继续的运行不存在。", details={"run_id": parent_run_id})
        if parent["thread_id"] != thread_id:
            raise StoreValidationError("只能继续同一会话中的运行。", details={"run_id": parent_run_id})
        thread = self._require_thread(thread_id)
        if thread["latest_run_id"] != parent_run_id or parent["status"] not in CONTINUE_ELIGIBLE_STATUSES:
            raise StoreConflictError(
                "continue_not_latest",
                "只能从该会话最近一轮失败、停止或中断的运行继续。",
                {
                    "from_run_id": parent_run_id,
                    "latest_run_id": thread["latest_run_id"],
                    "latest_run_status": thread["latest_run_status"],
                },
            )

    def _fetch_thread(self, thread_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM threads WHERE thread_id=?", (thread_id,)).fetchone()
        return _decode_thread_row(row) if row is not None else None

    def _require_thread(self, thread_id: str) -> dict[str, Any]:
        thread = self._fetch_thread(thread_id)
        if thread is None:
            raise StoreNotFoundError("会话不存在。", details={"thread_id": thread_id})
        return thread

    def _fetch_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return _decode_run_row(row) if row is not None else None

    def _fetch_run_by_client_request_id(self, client_request_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM runs WHERE client_request_id=?",
            (client_request_id,),
        ).fetchone()
        return _decode_run_row(row) if row is not None else None

    def _fetch_latest_run(self, thread_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT * FROM runs
            WHERE thread_id=?
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (thread_id,),
        ).fetchone()
        return _decode_run_row(row) if row is not None else None

    def _fetch_active_run(self, thread_id: str) -> dict[str, Any] | None:
        placeholders = ",".join("?" * len(ACTIVE_RUN_STATUSES))
        row = self._conn.execute(
            f"""
            SELECT * FROM runs
            WHERE thread_id=?
              AND status IN ({placeholders})
            LIMIT 1
            """,
            (thread_id, *ACTIVE_RUN_STATUSES),
        ).fetchone()
        return _decode_run_row(row) if row is not None else None
