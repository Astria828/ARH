from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from agent.store.config_access import _json_dump, _reject_secrets, _require_text, utc_now
from agent.store.errors import StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.event_access import MESSAGE_BODY_MAX_BYTES, utf8_size

PLAN_STATUSES = frozenset({"ready", "superseded"})
FINDING_STATUSES = frozenset({"open", "resolved", "dismissed"})
CHANGE_SET_STATUSES = frozenset({"pending", "ready", "failed", "empty"})
BASELINE_KINDS = frozenset({"git", "files"})
CHANGE_TYPES = frozenset({"added", "modified", "deleted"})
CONTENT_KINDS = frozenset({"text", "binary", "truncated", "skipped"})
CHANGE_SET_MAX_FILES = 200


def _relative_path(value: str, *, field: str) -> str:
    text = value.strip().replace("\\", "/")
    if not text or text.startswith("/") or text.startswith("~") or ":" in text:
        raise StoreValidationError(f"{field} 必须是相对路径。")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." for part in parts):
        raise StoreValidationError(f"{field} 必须是相对路径。")
    return "/".join(parts)


def _optional_relative_path(value: str | None, *, field: str) -> str | None:
    if value is None or not str(value).strip():
        return None
    return _relative_path(str(value), field=field)


def _optional_count(value: Any, *, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise StoreValidationError(f"{field} 必须是非负整数。")
    return value


def _decode_plan_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _decode_finding_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


def _decode_change_set_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw = data.get("baseline_json")
    data["baseline"] = json.loads(raw) if raw else None
    return data


def _decode_change_file_row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


class ArtifactAccessMixin:
    """thread_plans / review_findings / change_sets 访问函数。不采集 Diff 快照。"""

    _conn: sqlite3.Connection
    _lock: Any

    def save_thread_plan(
        self,
        *,
        thread_id: str,
        run_id: str,
        prompt: str,
        plan_text: str,
        project_id: str | None = None,
        plan_id: str | None = None,
        plan_path: str | None = None,
    ) -> dict[str, Any]:
        """保存方案。同一会话只保留最新一份 ready，更早的 ready 改为 superseded。"""

        thread_id = _require_text(thread_id, field="thread_id")
        run_id = _require_text(run_id, field="run_id")
        prompt = _require_text(prompt, field="prompt")
        plan_text = _require_text(plan_text, field="plan_text")
        if utf8_size(prompt) > MESSAGE_BODY_MAX_BYTES or utf8_size(plan_text) > MESSAGE_BODY_MAX_BYTES:
            raise StoreValidationError("方案正文超过上限。")
        _reject_secrets({"prompt": prompt, "plan_text": plan_text, "plan_path": plan_path})
        plan_path = _optional_relative_path(plan_path, field="plan_path")
        plan_id = plan_id or str(uuid4())
        plan_id = _require_text(plan_id, field="plan_id")

        with self._lock:
            try:
                thread = self._require_thread(thread_id)
                if thread["deletion_pending"]:
                    raise StoreConflictError("deletion_pending", "会话正在删除中。", {"thread_id": thread_id})
                run = self._fetch_run(run_id)
                if run is None or run["thread_id"] != thread_id:
                    raise StoreNotFoundError("方案所属运行不存在。", details={"run_id": run_id})
                project_id = project_id or thread["project_id"]
                if project_id != thread["project_id"] or project_id != run["project_id"]:
                    raise StoreValidationError("方案的项目与会话不一致。", details={"project_id": project_id})
                existing = self._conn.execute(
                    "SELECT thread_id, run_id FROM thread_plans WHERE plan_id=?",
                    (plan_id,),
                ).fetchone()
                if existing is not None and (
                    str(existing["thread_id"]) != thread_id or str(existing["run_id"]) != run_id
                ):
                    raise StoreValidationError("方案标识已属于其他会话。")
                now = utc_now()
                self._conn.execute(
                    """
                    UPDATE thread_plans
                    SET status='superseded'
                    WHERE thread_id=? AND status='ready' AND plan_id<>?
                    """,
                    (thread_id, plan_id),
                )
                self._conn.execute(
                    """
                    INSERT INTO thread_plans (
                      plan_id, project_id, thread_id, run_id, status, prompt, plan_text, plan_path, created_at
                    ) VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?)
                    ON CONFLICT(plan_id) DO UPDATE SET
                      status='ready',
                      prompt=excluded.prompt,
                      plan_text=excluded.plan_text,
                      plan_path=excluded.plan_path
                    """,
                    (plan_id, project_id, thread_id, run_id, prompt, plan_text, plan_path, now),
                )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            row = self._conn.execute("SELECT * FROM thread_plans WHERE plan_id=?", (plan_id,)).fetchone()
            assert row is not None
            return _decode_plan_row(row)

    def get_latest_thread_plan(
        self,
        thread_id: str,
        *,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        if status is not None and status not in PLAN_STATUSES:
            raise StoreValidationError(f"不支持的方案状态：{status}")
        with self._lock:
            if status is None:
                row = self._conn.execute(
                    """
                    SELECT * FROM thread_plans
                    WHERE thread_id=?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (thread_id,),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT * FROM thread_plans
                    WHERE thread_id=? AND status=?
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (thread_id, status),
                ).fetchone()
            return _decode_plan_row(row) if row is not None else None

    def list_thread_plans(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM thread_plans
                WHERE thread_id=?
                ORDER BY created_at ASC
                """,
                (thread_id,),
            ).fetchall()
            return [_decode_plan_row(row) for row in rows]

    def get_confirmable_thread_plan(self, thread_id: str) -> dict[str, Any] | None:
        """A newer planning or write run invalidates a prior implementation proposal."""
        with self._lock:
            plan = self.get_latest_thread_plan(thread_id, status="ready")
            if plan is None:
                return None
            origin = self._fetch_run(plan["run_id"])
            if origin is None or origin["status"] != "completed" or origin["task_kind"] != "planning":
                return None
            newer = self._conn.execute(
                """
                SELECT 1 FROM runs WHERE thread_id=? AND created_at>?
                  AND (task_kind='planning' OR permission_mode='write')
                LIMIT 1
                """,
                (thread_id, origin["created_at"]),
            ).fetchone()
            return None if newer else plan

    def add_review_finding(
        self,
        *,
        finding_id: str,
        project_id: str,
        thread_id: str,
        run_id: str,
        file: str,
        line: int | None,
        severity: str,
        title: str,
        description: str,
        status: str = "open",
    ) -> dict[str, Any]:
        finding_id = _require_text(finding_id, field="finding_id")
        project_id = _require_text(project_id, field="project_id")
        thread_id = _require_text(thread_id, field="thread_id")
        run_id = _require_text(run_id, field="run_id")
        file = _relative_path(file, field="file")
        severity = _require_text(severity, field="severity")
        title = _require_text(title, field="title")
        description = _require_text(description, field="description")
        if status not in FINDING_STATUSES:
            raise StoreValidationError(f"不支持的审查状态：{status}")
        if len(severity) > 32:
            raise StoreValidationError("severity 过长。")
        if line is not None and (isinstance(line, bool) or not isinstance(line, int) or line < 0):
            raise StoreValidationError("line 必须是非负整数。")
        _reject_secrets(
            {"file": file, "severity": severity, "title": title, "description": description}
        )

        with self._lock:
            thread = self._require_thread(thread_id)
            if thread["deletion_pending"]:
                raise StoreConflictError("deletion_pending", "会话正在删除中。", {"thread_id": thread_id})
            if thread["project_id"] != project_id:
                raise StoreValidationError("审查发现的项目与会话不一致。")
            run = self._fetch_run(run_id)
            if run is None or run["thread_id"] != thread_id or run["project_id"] != project_id:
                raise StoreNotFoundError("审查发现所属运行不存在。", details={"run_id": run_id})
            existing = self._conn.execute(
                "SELECT project_id, thread_id, run_id FROM review_findings WHERE finding_id=?",
                (finding_id,),
            ).fetchone()
            if existing is not None and (
                str(existing["project_id"]) != project_id
                or str(existing["thread_id"]) != thread_id
                or str(existing["run_id"]) != run_id
            ):
                raise StoreValidationError("审查发现标识已属于其他运行。")
            now = utc_now()
            try:
                self._conn.execute(
                    """
                    INSERT INTO review_findings (
                      finding_id, project_id, thread_id, run_id, file, line, severity,
                      title, description, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(finding_id) DO UPDATE SET
                      file=excluded.file,
                      line=excluded.line,
                      severity=excluded.severity,
                      title=excluded.title,
                      description=excluded.description,
                      status=excluded.status,
                      updated_at=excluded.updated_at
                    """,
                    (
                        finding_id,
                        project_id,
                        thread_id,
                        run_id,
                        file,
                        line,
                        severity,
                        title,
                        description,
                        status,
                        now,
                        now,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            row = self._conn.execute(
                "SELECT * FROM review_findings WHERE finding_id=?",
                (finding_id,),
            ).fetchone()
            assert row is not None
            return _decode_finding_row(row)

    def list_review_findings(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM review_findings
                WHERE thread_id=?
                ORDER BY created_at ASC
                """,
                (thread_id,),
            ).fetchall()
            return [_decode_finding_row(row) for row in rows]

    def list_findings(self, thread_id: str) -> list[dict[str, Any]]:
        return self.list_review_findings(thread_id)

    def save_change_set(
        self,
        *,
        run_id: str,
        status: str,
        baseline_kind: str,
        project_id: str | None = None,
        change_set_id: str | None = None,
        baseline: dict[str, Any] | None = None,
        coverage_note: str | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """按 run 保存一份变更集。files 为 None 时保留已有文件行，否则整表替换。"""

        run_id = _require_text(run_id, field="run_id")
        if status not in CHANGE_SET_STATUSES:
            raise StoreValidationError(f"不支持的变更集状态：{status}")
        if baseline_kind not in BASELINE_KINDS:
            raise StoreValidationError(f"不支持的基线类型：{baseline_kind}")
        if baseline is not None:
            if not isinstance(baseline, dict):
                raise StoreValidationError("baseline 必须是对象。")
            _reject_secrets(baseline)
        if coverage_note is not None:
            if not isinstance(coverage_note, str):
                raise StoreValidationError("coverage_note 必须是字符串。")
            _reject_secrets(coverage_note)
        normalized_files = None if files is None else [_normalize_change_file(item) for item in files]
        if normalized_files is not None and len(normalized_files) > CHANGE_SET_MAX_FILES:
            raise StoreValidationError(
                f"一轮变更最多记录 {CHANGE_SET_MAX_FILES} 个文件。",
                details={"file_count": len(normalized_files)},
            )

        with self._lock:
            run = self._fetch_run(run_id)
            if run is None:
                raise StoreNotFoundError("变更集所属运行不存在。", details={"run_id": run_id})
            thread = self._require_thread(run["thread_id"])
            if thread["deletion_pending"]:
                raise StoreConflictError(
                    "deletion_pending",
                    "会话正在删除中。",
                    {"thread_id": thread["thread_id"]},
                )
            project_id = project_id or run["project_id"]
            if project_id != run["project_id"]:
                raise StoreValidationError("变更集的项目与运行不一致。")
            existing = self._fetch_change_set_by_run(run_id)
            if existing is None:
                change_set_id = change_set_id or str(uuid4())
            elif change_set_id is not None and change_set_id != existing["change_set_id"]:
                raise StoreValidationError("一轮变更集的标识不能改变。")
            else:
                change_set_id = existing["change_set_id"]
            change_set_id = _require_text(str(change_set_id), field="change_set_id")
            now = utc_now()
            if existing is not None and baseline is None:
                baseline_json = existing.get("baseline_json")
            else:
                baseline_json = _json_dump(baseline) if baseline is not None else None
            if existing is not None and coverage_note is None:
                coverage_note = existing.get("coverage_note")
            try:
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO change_sets (
                          change_set_id, run_id, project_id, status, baseline_kind,
                          baseline_json, coverage_note, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            change_set_id,
                            run_id,
                            project_id,
                            status,
                            baseline_kind,
                            baseline_json,
                            coverage_note,
                            now,
                            now,
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE change_sets
                        SET status=?, baseline_kind=?, baseline_json=?, coverage_note=?, updated_at=?
                        WHERE change_set_id=?
                        """,
                        (status, baseline_kind, baseline_json, coverage_note, now, change_set_id),
                    )
                if normalized_files is not None:
                    self._conn.execute(
                        "DELETE FROM change_set_files WHERE change_set_id=?",
                        (change_set_id,),
                    )
                    self._conn.executemany(
                        """
                        INSERT INTO change_set_files (
                          id, change_set_id, path, change_type, additions, deletions,
                          content_kind, before_path, after_path, skip_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                item["id"],
                                change_set_id,
                                item["path"],
                                item["change_type"],
                                item["additions"],
                                item["deletions"],
                                item["content_kind"],
                                item["before_path"],
                                item["after_path"],
                                item["skip_reason"],
                            )
                            for item in normalized_files
                        ],
                    )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            saved = self._fetch_change_set_by_run(run_id)
            assert saved is not None
            return saved

    def get_change_set_for_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._fetch_change_set_by_run(run_id)

    def _fetch_change_set_by_run(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM change_sets WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        data = _decode_change_set_row(row)
        files = self._conn.execute(
            """
            SELECT * FROM change_set_files
            WHERE change_set_id=?
            ORDER BY path ASC
            """,
            (data["change_set_id"],),
        ).fetchall()
        data["files"] = [_decode_change_file_row(item) for item in files]
        return data


def _normalize_change_file(item: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise StoreValidationError("变更文件必须是对象。")
    _reject_secrets(item)
    change_type = item.get("change_type")
    content_kind = item.get("content_kind")
    if change_type not in CHANGE_TYPES:
        raise StoreValidationError(f"不支持的变更类型：{change_type}")
    if content_kind not in CONTENT_KINDS:
        raise StoreValidationError(f"不支持的内容类型：{content_kind}")
    file_id = str(item.get("id") or uuid4())
    skip_reason = item.get("skip_reason")
    if skip_reason is not None and not isinstance(skip_reason, str):
        raise StoreValidationError("skip_reason 必须是字符串。")
    return {
        "id": _require_text(file_id, field="id"),
        "path": _relative_path(str(item.get("path") or ""), field="path"),
        "change_type": change_type,
        "additions": _optional_count(item.get("additions"), field="additions"),
        "deletions": _optional_count(item.get("deletions"), field="deletions"),
        "content_kind": content_kind,
        "before_path": _optional_relative_path(item.get("before_path"), field="before_path"),
        "after_path": _optional_relative_path(item.get("after_path"), field="after_path"),
        "skip_reason": skip_reason,
    }
