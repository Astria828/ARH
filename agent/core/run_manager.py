"""Admission, fair project scheduling, and cleanup of local Agent runs."""

from __future__ import annotations

import logging
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

from openai import APIConnectionError, APIStatusError, APITimeoutError

from agent.backends.permissions import mask_secrets
from agent.core import change_set, settings
from agent.core.cancellation import Cancellation, RunCancelled, current_cancellation
from agent.core.graph import get_langgraph_store
from agent.core.model import ModelContext, SOCKS_DEPENDENCY_MESSAGE
from agent.core.model_profiles import accept_run_with_model
from agent.core.process_registry import ProcessCleanupUnconfirmed
from agent.core.repo_memory import get_project_memory
from agent.core.repo_memory_update import MemoryEvidence, update_project_memory_from_evidence
from agent.core.runtime import (
    _build_agent_user_content, _build_plan_user_content, _extract_best_plan_text,
    _is_plan_revision_prompt, _revision_source_prompt, run_agent_task,
)
from agent.core.run_permissions import GitHubGrant, github_grant, local_git_actions, requested_git_actions, requested_publication
from agent.core.task_intent import (
    classify_task_kind, explicitly_read_only, explicitly_requests_explanation, explicitly_requests_file_write,
    explicitly_requests_plan, is_read_only_task,
)
from agent.server import require_runnable_project
from agent.store import StoreConflictError, StoreNotFoundError, StoreValidationError
from agent.store.event_access import (
    MESSAGE_BODY_MAX_BYTES, STEP_DIFF, STEP_TODOS, clip_utf8, message_step_id,
    plan_step_id, subagent_step_id, tool_step_id,
)
from agent.store.run_access import CONTINUE_ELIGIBLE_STATUSES, TERMINAL_RUN_STATUSES, permission_mode_for_task_kind
from agent.tools.file_write import is_project_file_path

logger = logging.getLogger("agent.run.manager")
_APPROVE = re.compile(
    r"(?:请\s*)?(?:确认实施|确定实施|确认，实施|开始实施|可以实施|执行方案|"
    r"按(?:照)?方案实施|按照方案来|就按这个方案|确认该方案|同意方案|确认|同意|实施)"
    r"(?:\s*(?:(?:这|本|该)(?:个|份|版|一版)?\s*)?(?:review\s*)?(?:修复)?方案)?[。！!]?",
    re.IGNORECASE,
)
_CHANGED_APPROVAL = re.compile(
    r"^(?:请\s*)?(?:确定实施|确认实施|开始实施|按(?:照)?方案实施|执行方案|就按这个方案)"
    r"(?:\s*[，,；;：:]|\s*[^。！？\n]{0,24}方案)"
)
_PLAN_CONFIRMATION = re.compile(r"(?:是否|要不要)(?:现在|开始|确认|按该方案)?(?:实施|执行)(?:该方案|这个方案|上述方案)?\s*[？?]")
_CONTINUE = re.compile(r"(?:请)?(?:继续(?:执行|任务|实施|上(?:一)?次的?任务)?|接着做)(?:[，,。！!：:\s].*)?", re.DOTALL)
_FILE_ACTIONS = {"创建": "新建", "新建": "新建", "修改": "改写", "改写": "改写", "重写": "改写", "写入": "写入"}
_FILE_VERB = "|".join(_FILE_ACTIONS)
_FILE_CONFIRMATION = re.compile(rf"(?:我\s*)?(?:确认|同意)\s*({_FILE_VERB})(?:(?:该|这个|上述)?文件)?[。！!]?")
_FILE_PROPOSAL = re.compile(
    rf"^[ \t]*(?:(?:[-+*]|\d+[.)、])[ \t]+)?(?:我(?:会|将)(?:立即)?[ \t]*)?"
    rf"(?P<action>{_FILE_VERB})(?:文件)?[ \t]*[:：]?[ \t]*"
    r"(?P<path>`/project/[^`\r\n]+`|/project/[^\s`，。！？；：]+)[ \t]*[。！!]?[ \t]*$",
    re.MULTILINE,
)


@dataclass
class Work:
    run: dict
    model: ModelContext
    previous_run_id: str | None
    content: str
    plan_goal: str | None
    publication: GitHubGrant | None
    git_actions: frozenset[str]
    cancellation: Cancellation = field(default_factory=Cancellation)

    @property
    def writes(self):
        return self.run["permission_mode"] == "write"


class RunManager:
    def __init__(self, store, *, capacity=4, data_dir=None, execute=run_agent_task,
                 project_lookup=require_runnable_project):
        self.store = store
        self.capacity = capacity
        self.data_dir = data_dir or settings.ARH_DATA_DIR
        self.execute = execute
        self.project_lookup = project_lookup
        self.lock = RLock()
        self.pool = ThreadPoolExecutor(max_workers=capacity, thread_name_prefix="arh-run")
        self.waiting: list[Work] = []
        self.active: dict[str, Work] = {}
        self.closing = False

    def submit(self, *, project_id, thread_id, content, model_profile_id, client_request_id, from_run_id=None):
        prompt = content.strip()
        if not prompt:
            raise StoreValidationError("内容不能为空。", code="empty_content")
        with self.lock:
            if self.closing:
                raise StoreConflictError("storage_failed", "后端正在关闭。")
            thread = self.store.get_thread(thread_id) if thread_id else None
            if thread_id and thread is None:
                raise StoreNotFoundError("会话不存在。")
            if thread is not None:
                project_id = thread["project_id"]
                if thread["deletion_pending"]:
                    raise StoreConflictError("deletion_pending", "会话正在删除中。")
            duplicate = self.store.get_run_by_client_request_id(client_request_id)
            previous = self.store.get_latest_run(thread_id) if thread else None
            requested_kind = classify_task_kind(prompt)
            file_write = explicitly_requests_file_write(prompt)
            automatic_continue = thread is not None and _CONTINUE.fullmatch(prompt)
            if automatic_continue and from_run_id is None:
                if duplicate is not None:
                    from_run_id = duplicate["parent_run_id"]
                elif previous and (previous["status"] in CONTINUE_ELIGIBLE_STATUSES or requested_kind != "coding"):
                    from_run_id = previous["run_id"]
                elif not previous and requested_kind != "coding":
                    raise StoreConflictError("continue_not_latest", "当前会话没有可以继续的运行。")
            if duplicate is not None:
                accepted, _ = accept_run_with_model(
                    self.store, project_id=project_id, thread_id=thread_id, prompt=prompt,
                    client_request_id=client_request_id, task_kind=duplicate["task_kind"],
                    thread_model_profile_id=model_profile_id, parent_run_id=from_run_id,
                )
                return accepted

            project = self.project_lookup(project_id)
            if thread and self.store.get_active_run(thread_id):
                raise StoreConflictError("thread_busy", "当前会话已有活动运行。", {"thread_id": thread_id})
            plan_goal = None
            read_only = explicitly_read_only(prompt)
            publication = None if read_only else requested_publication(prompt, Path(project["root_path"]))
            plan = self.store.get_confirmable_thread_plan(thread_id) if thread else None
            if from_run_id is not None:
                if (previous is None or previous["run_id"] != from_run_id
                        or previous["status"] not in CONTINUE_ELIGIBLE_STATUSES):
                    raise StoreConflictError("continue_not_latest", "只能继续最近一轮失败、停止或中断的运行。")
                task_kind = previous["task_kind"]
                if explicitly_requests_plan(prompt):
                    task_kind = "planning"
                elif file_write or requested_kind == "coding":
                    task_kind = "coding"
                elif is_read_only_task(requested_kind) and not is_read_only_task(task_kind) and (
                    read_only or requested_kind == "review" or explicitly_requests_explanation(prompt)
                ):
                    task_kind = requested_kind
                resume_prompt = f"{prompt}\n\n上轮目标：{previous['prompt']}\n先核查已修改的文件和未确认的操作结果。"
                if task_kind == "planning":
                    plan_goal = resume_prompt
                    content = _build_plan_user_content(prompt=resume_prompt)
                else:
                    prior_plan = self.store.get_latest_thread_plan(thread_id, status="ready") if (
                        task_kind == "coding" and _APPROVE.fullmatch(previous["prompt"])
                    ) else None
                    content = _build_agent_user_content(
                        prompt=resume_prompt, display_prompt=prompt, task_kind=task_kind,
                        approved_plan=prior_plan["plan_text"] if prior_plan else None,
                    )
            elif confirmation := _FILE_CONFIRMATION.fullmatch(prompt):
                file_request = self._confirmed_file_request(previous, confirmation[1])
                if file_request is None:
                    raise StoreConflictError(
                        "file_write_not_confirmable", "上一轮没有可确认的单一文件操作。请在消息中写明要创建或改写的文件路径和内容。",
                    )
                task_kind = "coding"
                content = _build_agent_user_content(
                    prompt=file_request, display_prompt=prompt, task_kind=task_kind,
                )
            elif _APPROVE.fullmatch(prompt):
                if plan is None:
                    raise StoreConflictError("plan_not_confirmable", "当前会话没有可实施的最新方案。请说明要改什么，或先生成新方案。")
                task_kind = "coding"
                content = _build_agent_user_content(
                    prompt=plan["prompt"], display_prompt=prompt, task_kind=task_kind,
                    approved_plan=plan["plan_text"],
                )
            elif _CHANGED_APPROVAL.match(prompt) and not read_only and not explicitly_requests_plan(prompt):
                raise StoreConflictError("plan_scope_unclear", "确认指令附带了补充内容。请先调整方案，或单独发送明确的修改任务。")
            elif plan and not file_write and _is_plan_revision_prompt(prompt):
                task_kind = "planning"
                plan_goal = _revision_source_prompt(previous_source_prompt=plan["prompt"], revision_prompt=prompt)
                content = _build_plan_user_content(prompt=plan["prompt"], previous_plan=plan["plan_text"],
                                                   revision_prompt=prompt)
            else:
                task_kind = "sync" if publication and requested_kind not in {"planning", "coding"} else requested_kind
                if task_kind == "planning":
                    plan_goal = prompt
                    content = _build_plan_user_content(prompt=prompt)
                else:
                    content = _build_agent_user_content(prompt=prompt, task_kind=task_kind)

            writes = permission_mode_for_task_kind(task_kind) == "write"
            reason = self._blocked(project_id, writes, self.waiting)
            accepted, context = accept_run_with_model(
                self.store, project_id=project_id, thread_id=thread_id, prompt=prompt,
                client_request_id=client_request_id, task_kind=task_kind,
                thread_model_profile_id=model_profile_id, parent_run_id=from_run_id,
                status="queued" if reason else "running", queued_reason=reason,
            )
            assert context is not None
            work = Work(
                accepted["run"], context, previous["run_id"] if previous else None, content, plan_goal,
                publication if task_kind == "sync" else None,
                requested_git_actions(prompt) if task_kind == "sync" else frozenset(),
            )
            if reason:
                self.waiting.append(work)
            else:
                self._start(work)
            return accepted

    def _confirmed_file_request(self, previous: dict | None, verb: str) -> str | None:
        if previous is None or previous["status"] != "completed" or previous["permission_mode"] != "read":
            return None
        events = self.store.get_run_event_snapshot(previous["run_id"])["events"]
        proposals = {
            (event["action"], event["file_path"], event["requirements"])
            for event in events if event["kind"] == "file_write_proposal"
        }
        if proposals:
            if len(proposals) != 1:
                return None
            action, path, requirements = proposals.pop()
            if action != _FILE_ACTIONS[verb] or not is_project_file_path(path):
                return None
            return f"用户确认{action} `{path}`。只对这个项目文件执行该操作。\n写入要求：\n{requirements}"

        reply = next((event for event in reversed(events) if event.get("author") == "agent"), None)
        if reply is None or not reply.get("complete"):
            return None
        targets = {
            (_FILE_ACTIONS[match["action"]], match["path"].strip("`"))
            for match in _FILE_PROPOSAL.finditer(reply["content"])
        }
        if len(targets) != 1:
            return None
        action, path = targets.pop()
        if action != _FILE_ACTIONS[verb] or not is_project_file_path(path):
            return None
        return f"用户确认{action} `{path}`。只对这个项目文件执行该操作，并遵循上一轮针对它说明的内容和格式。"

    def _blocked(self, project_id, writes, earlier):
        if any(work.run["project_id"] == project_id and (work.writes or writes) for work in earlier):
            return "project_waiting"
        if any(work.run["project_id"] == project_id and (work.writes or writes) for work in self.active.values()):
            return "project_busy"
        if len(self.active) >= self.capacity:
            return "capacity"
        return None

    def _start(self, work):
        run_id = work.run["run_id"]
        self.active[run_id] = work
        self.pool.submit(self._worker, work)

    def _dispatch(self):
        if self.closing:
            return
        blocked = []
        for work in self.waiting:
            run = work.run
            if self._blocked(run["project_id"], work.writes, blocked):
                blocked.append(work)
                continue
            self.store.update_run_status(run["run_id"], "running")
            self._start(work)
        self.waiting = blocked

    def cancel(self, run_id):
        with self.lock:
            run = self.store.get_run(run_id)
            if run is None:
                raise StoreNotFoundError("运行不存在。")
            if run["status"] in TERMINAL_RUN_STATUSES:
                return run
            if run["status"] == "queued":
                run = self.store.update_run_status(run_id, "cancelled", error="尚未执行。")
                self.waiting = [work for work in self.waiting if work.run["run_id"] != run_id]
                self._dispatch()
                return run
            work = self.active.get(run_id)
            if run["status"] == "running":
                run = self.store.update_run_status(run_id, "cancelling")
            if work is not None:
                work.cancellation.cancel()
            return run

    def shutdown(self):
        with self.lock:
            self.closing = True
            for run_id in [work.run["run_id"] for work in self.waiting] + list(self.active):
                self.cancel(run_id)
        self.pool.shutdown(wait=True)

    def _worker(self, work):
        run = work.run
        run_id = run["run_id"]
        scope = current_cancellation.set(work.cancellation)
        grant_scope = github_grant.set(work.publication)
        git_scope = local_git_actions.set(work.git_actions)
        baseline = None
        root = None
        sink = RunEvents(self.store, work)
        error = None
        final_text = ""
        cleanup_unconfirmed = False
        initial_memory = None
        memory_store = None
        try:
            work.cancellation.check()
            root = Path(self.project_lookup(run["project_id"])["root_path"])
            if run["task_kind"] in {"analysis", "coding"}:
                try:
                    memory_store = get_langgraph_store()
                    initial_memory = get_project_memory(memory_store, run["project_id"])
                except Exception as exc:
                    logger.warning("项目记忆快照不可用：run_id=%s error_type=%s", run_id, type(exc).__name__)
            if work.writes:
                try:
                    baseline = change_set.capture(root)
                    self._diff(run_id, "pending", baseline.kind, baseline={
                        "git_status": baseline.git_status, "git_head": baseline.git_head,
                    })
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                    self._diff(run_id, "failed", coverage_note="无法采集运行开始时的项目基线。")
            work.cancellation.check()
            final_text = self.execute(
                run=run, previous_run_id=work.previous_run_id, model_context=work.model,
                cancellation=work.cancellation, event_sink=sink, content=work.content,
            )
            work.cancellation.check()
            if not sink.messages and final_text:
                sink("text_delta", {"message_id": f"{run_id}-reply", "assistant_index": 1,
                                    "content": final_text, "complete": True})
        except RunCancelled:
            pass
        except ProcessCleanupUnconfirmed:
            cleanup_unconfirmed = True
        except Exception as exc:
            error = _run_error(exc)
            logger.warning("运行失败：run_id=%s error_type=%s", run_id, type(exc).__name__)
        finally:
            current_cancellation.reset(scope)
            github_grant.reset(grant_scope)
            local_git_actions.reset(git_scope)
        if cleanup_unconfirmed:
            with self.lock:
                self.store.update_run_status(run_id, "cancelling", error="进程树清理待确认，请重启 ARH 后检查运行。")
            return
        try:
            if baseline is not None:
                self._capture_diff(run_id, root, baseline)
            elif not work.writes:
                self._diff(run_id, "empty")
        except Exception as exc:
            logger.warning("Diff 状态保存失败：run_id=%s error_type=%s", run_id, type(exc).__name__)
        with self.lock:
            cancelled = work.cancellation.requested
            if not cancelled and not error and work.plan_goal and final_text:
                try:
                    self._save_plan(work, sink, final_text)
                except Exception:
                    error = "无法保存规划方案。"
            status = "cancelled" if cancelled else "failed" if error else "completed"
            if cancelled or error:
                sink.fail_open_tools("运行已停止。" if cancelled else "运行失败，步骤未确认完成。")
            if status == "completed" and initial_memory is not None and sink.memory_evidence:
                try:
                    update_project_memory_from_evidence(
                        memory_store, run["project_id"], initial=initial_memory,
                        root=root, evidence=sink.memory_evidence,
                    )
                except Exception as exc:
                    logger.warning("项目记忆未更新：run_id=%s error_type=%s", run_id, type(exc).__name__)
            self.store.update_run_status(run_id, status, error=None if cancelled else error)
            self.active.pop(run_id)
            self._dispatch()

    def _save_plan(self, work, sink, final_text):
        plan_text = _extract_best_plan_text([
            {"type": "ai", "content": text} for text in sink.answers.values()
        ]) or final_text
        body = _PLAN_CONFIRMATION.sub("", plan_text).strip()
        if not body or not any(_PLAN_CONFIRMATION.search(text) for text in [*sink.answers.values(), final_text]):
            return
        if not _PLAN_CONFIRMATION.search(plan_text):
            plan_text = body + "\n\n是否确认实施该方案？"
        run = work.run
        plan = self.store.save_thread_plan(
            thread_id=run["thread_id"], run_id=run["run_id"],
            prompt=clip_utf8(work.plan_goal, MESSAGE_BODY_MAX_BYTES)[0],
            plan_text=clip_utf8(sink.clean(plan_text), MESSAGE_BODY_MAX_BYTES)[0],
        )
        self.store.upsert_run_event(run["run_id"], step_id=plan_step_id(plan["plan_id"]), kind="plan_ready",
                                    payload={"plan_id": plan["plan_id"], "plan_text": plan["plan_text"]})

    def _capture_diff(self, run_id, root, baseline):
        try:
            end = change_set.capture(root, kind=baseline.kind)
            rows, coverage = change_set.collect_changes(baseline, end, self.data_dir / "changes" / run_id)
            status = "ready" if rows else "failed" if coverage else "empty"
            self._diff(run_id, status, baseline.kind, files=rows, coverage_note=coverage)
        except Exception:
            self._diff(run_id, "failed", baseline.kind, coverage_note="无法完成本轮项目变更采集。")

    def _diff(self, run_id, status, kind="files", **fields):
        saved = self.store.save_change_set(run_id=run_id, status=status, baseline_kind=kind, **fields)
        rows = saved["files"]
        self.store.upsert_run_event(run_id, step_id=STEP_DIFF, kind="diff_summary", payload={
            "change_set_status": status, "file_count": len(rows),
            "additions": sum(row["additions"] or 0 for row in rows),
            "deletions": sum(row["deletions"] or 0 for row in rows),
        })


class RunEvents:
    def __init__(self, store, work):
        self.store = store
        self.run_id = work.run["run_id"]
        self.key = work.model.api_key.get_secret_value() if work.model.api_key else ""
        self.messages = set()
        self.answers = {}
        self.tools = {}
        self.subagents = {}
        self.memory_evidence: list[MemoryEvidence] = []
        self.lock = RLock()

    def clean(self, value):
        if self.key:
            value = value.replace(self.key, "***")
        return mask_secrets(value)

    def __call__(self, kind, fields):
        with self.lock:
            data = {key: self.clean(value) if isinstance(value, str) else value for key, value in fields.items()}
            if kind in {"message_start", "text_delta"}:
                self._message(kind, data)
                return
            status = data.get("status")
            if kind.startswith("tool_"):
                step = tool_step_id(data.pop("id"))
                if kind == "tool_end":
                    self.tools.pop(step, None)
                    if status == "completed" and not data.get("result_unknown") and len(self.memory_evidence) < 100:
                        if data.get("name") == "read_file" and data.get("file_path"):
                            self.memory_evidence.append(MemoryEvidence("read_file", data["file_path"]))
                        elif data.get("name") == "execute" and data.get("exit_code") == 0 and data.get("command"):
                            self.memory_evidence.append(MemoryEvidence("execute", data["command"], data.get("cwd", "")))
                else:
                    self.tools[step] = data
            elif kind == "subagent_status":
                step = subagent_step_id(data.pop("id"))
                if status == "running":
                    self.subagents[step] = data["name"]
                else:
                    self.subagents.pop(step, None)
            elif kind == "todo_delta":
                step = STEP_TODOS
                data = {"todos": [{**todo, "content": self.clean(todo["content"])} for todo in data["todos"]]}
            elif kind == "file_write_proposal":
                step = f"file_write:{data.pop('id')}"
            else:
                return
            self.store.upsert_run_event(self.run_id, step_id=step, kind=kind, payload=data,
                                        status=status, title=data.get("title"))

    def _message(self, kind, data):
        message_id = data["message_id"]
        step = message_step_id(message_id)
        if message_id not in self.messages:
            self.store.upsert_run_event(self.run_id, step_id=step, kind="message_start", payload={
                "message_id": message_id, "message_index": int(data.get("assistant_index", 1)),
                "author": "agent", "content": "", "complete": False,
            })
            self.messages.add(message_id)
        if kind == "text_delta":
            if data.get("complete"):
                self.answers[message_id] = clip_utf8(data["content"], MESSAGE_BODY_MAX_BYTES)[0]
            self.store.upsert_run_event(self.run_id, step_id=step, kind=kind, payload={
                "content": data["content"], "complete": bool(data.get("complete")),
            })

    def fail_open_tools(self, note):
        for step, data in self.tools.items():
            self.store.upsert_run_event(self.run_id, step_id=step, kind="tool_end", status="failed",
                                        payload={"output": note, "result_unknown": data.get("name") in {
                                            "open_github_pull_request", "publish_github_pr_comment",
                                        }})
        for step, name in self.subagents.items():
            self.store.upsert_run_event(self.run_id, step_id=step, kind="subagent_status", status="failed",
                                        payload={"name": name, "output": note})


def _run_error(exc):
    if isinstance(exc, ImportError) and "socksio" in str(exc).lower():
        return SOCKS_DEPENDENCY_MESSAGE
    if isinstance(exc, APITimeoutError):
        return "模型服务请求超时。"
    if isinstance(exc, APIConnectionError):
        return "无法连接模型服务。"
    if isinstance(exc, APIStatusError):
        return f"模型服务返回 HTTP {exc.status_code}。"
    if getattr(exc, "code", None) == "project_path_missing":
        return "项目路径不可用，请重新绑定。"
    return "运行失败，请查看本轮事件。"
