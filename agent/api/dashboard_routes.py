"""Session and thread queries for the local dashboard."""

from fastapi import APIRouter

from agent.core.graph import get_store
from agent.core.model_profiles import resolved_model_payload
from agent.store import StoreNotFoundError

dashboard_router = APIRouter(prefix="/dashboard/api")

_THREAD_FIELDS = (
    "thread_id", "project_id", "title", "latest_run_id", "latest_run_status",
    "created_at", "updated_at", "deletion_pending", "deletion_error",
)
_RUN_FIELDS = ("run_id", "status", "task_kind", "permission_mode", "created_at", "finished_at")
_MESSAGE_FIELDS = ("message_id", "run_id", "step_id", "seq", "message_index", "author",
                   "content", "created_at", "complete")


def _thread_summary(store, thread):
    return {
        **{key: thread[key] for key in _THREAD_FIELDS},
        "resolved_model": resolved_model_payload(store, thread),
    }


def _thread_payload(thread):
    store = get_store()
    result = _thread_summary(store, thread)
    result["model_profile_id"] = thread["model_profile_id"]
    result["latest_plan"] = None
    result["messages"] = []
    result["runs"] = []
    if not thread["deletion_pending"]:
        plan = store.get_latest_thread_plan(thread["thread_id"])
        if plan:
            result["latest_plan"] = {key: plan[key] for key in ("plan_id", "run_id", "status", "plan_text")}
            result["latest_plan"]["can_implement"] = bool(store.get_confirmable_thread_plan(thread["thread_id"]))
        result["messages"] = [
            {key: event[key] for key in _MESSAGE_FIELDS}
            for event in store.list_thread_messages(thread["thread_id"])
        ]
        result["runs"] = [
            {key: run[key] for key in _RUN_FIELDS}
            for run in store.list_runs(thread["thread_id"])
        ]
    return result


@dashboard_router.get("/session")
def dashboard_session():
    return {"ok": True}


@dashboard_router.get("/threads")
def dashboard_threads(project_id: str | None = None, limit: int = 50):
    if project_id is None:
        return []
    store = get_store()
    return [_thread_summary(store, thread) for thread in store.list_threads(project_id=project_id, limit=limit)]


@dashboard_router.get("/threads/{thread_id}")
def dashboard_thread_detail(thread_id: str):
    thread = get_store().get_thread(thread_id)
    if thread is None:
        raise StoreNotFoundError("会话不存在。")
    return _thread_payload(thread)
