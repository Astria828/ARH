"""HTTP endpoints over the persistent run lifecycle and SSE snapshots."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from threading import Lock
from typing import Any

from fastapi import APIRouter, Body, Query, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from agent.core import settings
from agent.core.change_set import diff_file
from agent.core.graph import get_store
from agent.core.http_errors import error_response
from agent.core.startup_repair import delete_pending_thread
from agent.server import ProjectRunError
from agent.store import StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.config_access import UNSET
from agent.store.run_access import ACTIVE_RUN_STATUSES

run_router = APIRouter(prefix="/dashboard/api")


class Subscription:
    def __init__(self, run_id):
        self.run_id = run_id
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self.lock = Lock()
        self.queue = deque()
        self.overflow = False

    def publish(self, event):
        if event["run_id"] != self.run_id:
            return
        with self.lock:
            if self.overflow:
                return
            if len(self.queue) >= 128:
                self.overflow = True
                self.queue.clear()
            else:
                self.queue.append(event)
                if len(self.queue) > 1:
                    return
            try:
                self.loop.call_soon_threadsafe(self.ready.set)
            except RuntimeError:
                pass

    def take(self):
        self.ready.clear()
        with self.lock:
            events = list(self.queue)
            self.queue.clear()
            return events, self.overflow


def _encode(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


async def _events(run_id, cursor):
    store = get_store()
    subscriber = Subscription(run_id)
    try:
        snapshot = store.subscribe_run(run_id, cursor, subscriber.publish)
        for event in snapshot["events"]:
            yield _encode(event["kind"], event)
        cursor = snapshot["cursor"]
        live = snapshot["live"]
        while live:
            try:
                await asyncio.wait_for(subscriber.ready.wait(), timeout=10)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            events, overflow = subscriber.take()
            if overflow:
                return
            for event in events:
                if event["seq"] <= cursor:
                    continue
                cursor = event["seq"]
                yield _encode(event["kind"], event)
                if event["kind"] == "run_terminal":
                    live = False
        yield _encode("stream_end", {"run_id": run_id, "cursor": cursor})
    except StoreNotFoundError:
        return
    finally:
        store.remove_event_listener(subscriber.publish)


def _stream(run_id, cursor=0):
    return StreamingResponse(
        _events(run_id, cursor), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _text(body, field, *, required=True):
    raw = body.get(field)
    if raw is None and not required:
        return None
    if not isinstance(raw, str):
        raise StoreValidationError(f"{field} 必须是字符串。")
    value = raw.strip()
    if not value:
        code = "empty_content" if field == "content" else "invalid_request"
        raise StoreValidationError(f"{field} 不能为空。", code=code)
    return value


def _submit(request, body, thread_id=None, continuing=False):
    if not isinstance(body, dict):
        raise StoreValidationError("请求体必须是 JSON 对象。")
    allowed = {"client_request_id", "content", "model_profile_id", "project_id"}
    if continuing:
        allowed.add("from_run_id")
    if body.keys() - allowed:
        raise StoreValidationError("请求包含不支持的字段。")
    profile_id = _text(body, "model_profile_id", required=False) if "model_profile_id" in body else UNSET
    try:
        accepted = request.app.state.run_manager.submit(
            project_id=_text(body, "project_id") if thread_id is None else None,
            thread_id=thread_id, content=_text(body, "content"),
            model_profile_id=profile_id, client_request_id=_text(body, "client_request_id"),
            from_run_id=_text(body, "from_run_id") if continuing else None,
        )
    except ProjectRunError as exc:
        status = {"not_found": 404, "project_archived": 409, "project_path_missing": 422}.get(exc.code, 400)
        return error_response(status, exc.code, exc.message, exc.details)
    return _stream(accepted["run"]["run_id"])


@run_router.post("/threads/stream-message")
def submit_new(request: Request, body: Any = Body(default=None)):
    return _submit(request, body)


@run_router.post("/threads/{thread_id}/stream-message")
def submit_existing(thread_id: str, request: Request, body: Any = Body(default=None)):
    return _submit(request, body, thread_id)


@run_router.post("/threads/{thread_id}/continue")
def continue_run(thread_id: str, request: Request, body: Any = Body(default=None)):
    return _submit(request, body, thread_id, continuing=True)


@run_router.delete("/threads/{thread_id}")
def delete_thread(thread_id: str, request: Request):
    store = get_store()
    with request.app.state.run_manager.lock:
        store.begin_delete_thread(thread_id)
        done = delete_pending_thread(
            store, thread_id, data_dir=settings.ARH_DATA_DIR, checkpoint_db=settings.CHECKPOINT_DB_PATH,
        )
    if done:
        return Response(status_code=204)
    thread = store.get_thread(thread_id)
    return JSONResponse({key: thread[key] for key in ("thread_id", "deletion_pending", "deletion_error")}, status_code=202)


def _require_run(run_id):
    store = get_store()
    run = store.get_run(run_id)
    if run is None:
        raise StoreNotFoundError("运行不存在。")
    thread = store.get_thread(run["thread_id"])
    if thread is None:
        raise StoreNotFoundError("会话不存在。")
    if thread["deletion_pending"]:
        raise StoreConflictError("deletion_pending", "会话正在删除中。")
    return run


@run_router.get("/runs/by-request/{client_request_id}")
def run_by_request(client_request_id: str):
    run = get_store().get_run_by_client_request_id(client_request_id)
    if run is None:
        raise StoreNotFoundError("尚未找到此提交。")
    return _require_run(run["run_id"])


@run_router.get("/runs/{run_id}")
def run_detail(run_id: str):
    return _require_run(run_id)


@run_router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, request: Request):
    _require_run(run_id)
    return request.app.state.run_manager.cancel(run_id)


@run_router.get("/runs/{run_id}/events")
def run_events(run_id: str, after_seq: int = Query(0)):
    _require_run(run_id)
    return get_store().get_run_event_snapshot(run_id, after_seq=after_seq)


@run_router.get("/runs/{run_id}/live")
def run_live(run_id: str, after_seq: int = Query(0)):
    _require_run(run_id)
    get_store().get_run_event_snapshot(run_id, after_seq=after_seq)
    return _stream(run_id, after_seq)


@run_router.get("/runs/{run_id}/diff")
def run_diff(run_id: str):
    run = _require_run(run_id)
    change = get_store().get_change_set_for_run(run_id)
    if change is None:
        status = "pending" if run["status"] in ACTIVE_RUN_STATUSES else "failed" if run["started_at"] else "empty"
        return {"run_id": run_id, "status": status, "baseline_kind": None, "coverage_note": None, "files": []}
    try:
        files = [diff_file(row, settings.ARH_DATA_DIR / "changes" / run_id) for row in change["files"]]
    except (OSError, UnicodeError):
        return {"run_id": run_id, "status": "failed", "baseline_kind": change["baseline_kind"],
                "coverage_note": "历史快照不可读取。", "files": []}
    return {"run_id": run_id, "status": change["status"], "baseline_kind": change["baseline_kind"],
            "coverage_note": change["coverage_note"], "files": files}


@run_router.post("/runs/{run_id}/revert")
def revert_run(run_id: str):
    _require_run(run_id)
    return error_response(501, "not_implemented", "当前阶段暂未提供本轮撤销。")
