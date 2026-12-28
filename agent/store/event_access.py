from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from agent.store.config_access import (
    ACTIVE_RUN_STATUSES,
    _json_dump,
    _reject_secrets,
    _require_text,
    utc_now,
)
from agent.store.errors import StoreNotFoundError, StoreValidationError

TOOL_PAYLOAD_MAX_BYTES = 32 * 1024
MESSAGE_BODY_MAX_BYTES = 1024 * 1024
MESSAGE_KINDS = frozenset({"user_message", "message_start", "text_delta"})
TOOL_KINDS = frozenset({"tool_start", "tool_progress", "tool_end"})
STEP_ACCEPTED = "accepted"
STEP_RUN = "run"
STEP_TERMINAL = "terminal"
STEP_TODOS = "todos"
STEP_DIFF = "diff"

EventListener = Callable[[dict[str, Any]], None]


def message_step_id(message_id: str) -> str:
    return f"message:{message_id}"


def tool_step_id(tool_call_id: str) -> str:
    return f"tool:{tool_call_id}"


def plan_step_id(plan_id: str) -> str:
    return f"plan:{plan_id}"


def subagent_step_id(subagent_id: str) -> str:
    return f"subagent:{subagent_id}"


def utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


def clip_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


def _merge_payload(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in incoming.items():
        if value is None and key in merged:
            continue
        merged[key] = value
    return merged


def _truncate_tool_payload(payload: dict[str, Any]) -> tuple[dict[str, Any], int]:
    raw = _json_dump(payload)
    if utf8_size(raw) <= TOOL_PAYLOAD_MAX_BYTES:
        return payload, 0
    trimmed = dict(payload)
    output = str(trimmed.get("output") or "")
    overhead = utf8_size(_json_dump({**trimmed, "output": ""}))
    budget = TOOL_PAYLOAD_MAX_BYTES - overhead - 8
    if budget < 0:
        trimmed["output"] = ""
    else:
        trimmed["output"] = clip_utf8(output, budget)[0]
    trimmed["truncated"] = True
    return trimmed, 1


def _flatten_event(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    payload = json.loads(data["payload"]) if data.get("payload") else {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    event = dict(payload)
    event.update(
        {
            "event_id": data["event_id"],
            "seq": int(data["seq"]),
            "step_id": data["step_id"],
            "kind": data["kind"],
            "project_id": data["project_id"],
            "thread_id": data["thread_id"],
            "run_id": data["run_id"],
            "status": data["status"],
            "title": data["title"],
            "truncated": bool(data["truncated"] or event.get("truncated")),
            "created_at": data["created_at"],
            "updated_at": data["updated_at"],
        }
    )
    return event


class EventAccessMixin:
    """run_events 累计状态：同事务递增 last_seq，提交后才通知。"""

    _conn: sqlite3.Connection
    _lock: Any

    def add_event_listener(self, listener: EventListener) -> None:
        with self._lock:
            self._event_listeners().append(listener)

    def subscribe_run(self, run_id: str, after_seq: int, listener: EventListener) -> dict[str, Any]:
        with self._lock:
            snapshot = self.get_run_event_snapshot(run_id, after_seq=after_seq)
            if snapshot["live"]:
                self._event_listeners().append(listener)
            return snapshot

    def remove_event_listener(self, listener: EventListener) -> None:
        with self._lock:
            listeners = self._event_listeners()
            if listener in listeners:
                listeners.remove(listener)

    def upsert_run_event(
        self,
        run_id: str,
        *,
        step_id: str,
        kind: str,
        payload: dict[str, Any] | None = None,
        status: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                event = self._upsert_run_event_unlocked(
                    run_id,
                    step_id=step_id,
                    kind=kind,
                    payload=payload or {},
                    status=status,
                    title=title,
                )
                self._conn.commit()
            except Exception:
                self._rollback_if_needed()
                raise
            self._flush_event_notifications()
            return event

    def get_run_event_snapshot(self, run_id: str, *, after_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            own_transaction = not self._conn.in_transaction
            if own_transaction:
                self._conn.execute("BEGIN")
            try:
                run = self._fetch_run(run_id)
                if run is None:
                    raise StoreNotFoundError("运行不存在。", details={"run_id": run_id})
                last_seq = int(run["last_seq"] or 0)
                if after_seq < 0 or after_seq > last_seq:
                    raise StoreValidationError(
                        "after_seq 超出当前游标范围。",
                        details={"after_seq": after_seq, "cursor": last_seq},
                    )
                rows = self._conn.execute(
                    """
                    SELECT * FROM run_events
                    WHERE run_id=? AND seq>?
                    ORDER BY seq ASC
                    """,
                    (run_id, after_seq),
                ).fetchall()
            finally:
                if own_transaction:
                    self._conn.rollback()
            return {
                "run_id": run_id,
                "status": run["status"],
                "events": [_flatten_event(row) for row in rows],
                "cursor": last_seq,
                "live": run["status"] in ACTIVE_RUN_STATUSES,
            }

    def list_thread_messages(self, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT run_events.*
                FROM run_events
                JOIN runs ON runs.run_id = run_events.run_id
                WHERE run_events.thread_id=?
                  AND run_events.step_id LIKE 'message:%'
                ORDER BY runs.created_at ASC,
                         CAST(json_extract(run_events.payload, '$.message_index') AS INTEGER) ASC
                """,
                (thread_id,),
            ).fetchall()
            return [_flatten_event(row) for row in rows]

    def _upsert_run_event_unlocked(
        self,
        run_id: str,
        *,
        step_id: str,
        kind: str,
        payload: dict[str, Any],
        status: str | None = None,
        title: str | None = None,
    ) -> dict[str, Any]:
        run = self._fetch_run(run_id)
        if run is None:
            raise StoreNotFoundError("运行不存在。", details={"run_id": run_id})
        step_id = _require_text(step_id, field="step_id")
        kind = _require_text(kind, field="kind")
        if not isinstance(payload, dict):
            raise StoreValidationError("event payload 必须是对象。")
        _reject_secrets(payload)

        existing = self._conn.execute(
            "SELECT * FROM run_events WHERE run_id=? AND step_id=?",
            (run_id, step_id),
        ).fetchone()
        existing_payload = json.loads(existing["payload"]) if existing is not None else {}
        if not isinstance(existing_payload, dict):
            existing_payload = {}

        truncated = 0
        if kind in TOOL_KINDS or kind == "subagent_status":
            next_payload = _merge_payload(existing_payload, payload)
            next_payload, truncated = _truncate_tool_payload(next_payload)
        elif kind in MESSAGE_KINDS:
            next_payload, truncated = self._message_payload(existing_payload, payload, kind)
        elif kind == "plan_ready":
            next_payload = dict(payload)
            plan_text = str(next_payload.get("plan_text") or "")
            plan_text, clipped = clip_utf8(plan_text, MESSAGE_BODY_MAX_BYTES)
            next_payload["plan_text"] = plan_text
            if clipped:
                next_payload["output_limit_reached"] = True
                truncated = 1
        else:
            next_payload = dict(payload)

        now = utc_now()
        self._conn.execute(
            "UPDATE runs SET last_seq = last_seq + 1, updated_at=? WHERE run_id=?",
            (now, run_id),
        )
        seq_row = self._conn.execute("SELECT last_seq FROM runs WHERE run_id=?", (run_id,)).fetchone()
        seq = int(seq_row["last_seq"])
        event_id = str(uuid4())
        created_at = existing["created_at"] if existing is not None else now
        next_status = status if status is not None else (existing["status"] if existing is not None else None)
        next_title = title if title is not None else (existing["title"] if existing is not None else None)
        encoded_payload = _json_dump(next_payload)
        if existing is None:
            self._conn.execute(
                """
                INSERT INTO run_events (
                  event_id, project_id, thread_id, run_id, step_id, seq, kind,
                  status, title, payload, truncated, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    run["project_id"],
                    run["thread_id"],
                    run_id,
                    step_id,
                    seq,
                    kind,
                    next_status,
                    next_title,
                    encoded_payload,
                    truncated,
                    created_at,
                    now,
                ),
            )
        else:
            self._conn.execute(
                """
                UPDATE run_events
                SET event_id=?, seq=?, kind=?, status=?, title=?, payload=?, truncated=?, updated_at=?
                WHERE run_id=? AND step_id=?
                """,
                (
                    event_id,
                    seq,
                    kind,
                    next_status,
                    next_title,
                    encoded_payload,
                    truncated,
                    now,
                    run_id,
                    step_id,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM run_events WHERE run_id=? AND step_id=?",
            (run_id, step_id),
        ).fetchone()
        assert row is not None
        event = _flatten_event(row)
        self._pending_event_notifications().append(event)
        return event

    def _message_payload(
        self,
        existing: dict[str, Any],
        incoming: dict[str, Any],
        kind: str,
    ) -> tuple[dict[str, Any], int]:
        if existing:
            message_id = str(existing["message_id"])
            message_index = int(existing["message_index"])
            created_at = str(existing["created_at"])
            author = str(existing.get("author") or incoming.get("author") or "agent")
        else:
            message_id = str(incoming.get("message_id") or uuid4())
            if "message_index" not in incoming:
                raise StoreValidationError("message_index 必填。")
            message_index = int(incoming["message_index"])
            created_at = str(incoming.get("created_at") or utc_now())
            author = "user" if kind == "user_message" else str(incoming.get("author") or "agent")
        content = incoming.get("content")
        if content is None:
            content = existing.get("content", "") if existing else ""
        content = str(content)
        content, clipped = clip_utf8(content, MESSAGE_BODY_MAX_BYTES)
        complete = incoming.get("complete")
        if complete is None:
            complete = True if kind == "user_message" else bool(existing.get("complete")) if existing else False
        payload = {
            "message_id": message_id,
            "message_index": message_index,
            "author": author,
            "content": content,
            "created_at": created_at,
            "complete": bool(complete),
            "mode": "replace",
        }
        truncated = 0
        if clipped:
            payload["output_limit_reached"] = True
            truncated = 1
        return payload, truncated

    def _event_listeners(self) -> list[EventListener]:
        listeners = getattr(self, "_event_listener_fns", None)
        if listeners is None:
            self._event_listener_fns = []
            listeners = self._event_listener_fns
        return listeners

    def _pending_event_notifications(self) -> list[dict[str, Any]]:
        pending = getattr(self, "_pending_event_fns", None)
        if pending is None:
            self._pending_event_fns = []
            pending = self._pending_event_fns
        return pending

    def _flush_event_notifications(self) -> None:
        events = list(self._pending_event_notifications())
        self._pending_event_fns = []
        for event in events:
            for listener in list(self._event_listeners()):
                listener(event)

    def _clear_event_notifications(self) -> None:
        self._pending_event_fns = []

    def _rollback_if_needed(self) -> None:
        self._clear_event_notifications()
        if self._conn.in_transaction:
            self._conn.rollback()
