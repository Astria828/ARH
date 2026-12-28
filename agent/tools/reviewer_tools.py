"""代码审查结果工具。

这些工具把模型发现的问题保存到业务 SQLite Store 中，供前端、任务详情页或后续流程读取。
与直接把审查结论写在自然语言回复中相比，结构化保存可以支持筛选、排序、状态流转和二次汇总。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from langchain_core.tools import tool

from agent.backends.permissions import mask_secrets
from agent.core.change_set import diff_file
from agent.core.graph import get_store
from agent.core.settings import ARH_DATA_DIR
from agent.core.startup_repair import contained_resource_dir
from agent.reviewer_diff import (
    DiffFile, DiffSummary, parse_unified_diff, review_evidence, run_project_git_diff, validate_finding_location,
)
from agent.store.errors import StoreError
from agent.tools.runtime_context import get_runtime_project_id, get_runtime_run_id, get_runtime_task_kind, get_runtime_thread_id

DEFAULT_RULES_PATH = Path(__file__).resolve().parents[1] / "reviewer_rules" / "default_review_rules.md"


def _compact_diff_for_model(raw_diff: str, *, limit: int = 20000) -> str:
    """限制传给模型的 diff 文本长度，避免 reviewer 首轮上下文过大。"""

    text = raw_diff.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n\n...（diff 内容过长，已截断；必要时请读取具体文件继续审查）"


@tool
def load_default_review_rules() -> dict[str, Any]:
    """读取项目内置的默认代码审查规则。

    这个工具只读取 ARH 内置规则，不访问用户项目。
    Reviewer 应先用 `read_file` 读取 `/project/REVIEW_RULES.md`。
    项目里没有这份补充规则时，再调用本工具。
    这样可以避免工具内部私自创建 backend，保证文件访问都走 Agent 运行时
    统一注入的 backend 和权限边界。

    Returns:
        包含规则来源和 Markdown 文本的字典。
    """

    default_rules = DEFAULT_RULES_PATH.read_text(encoding="utf-8").strip()
    source = "agent/reviewer_rules/default_review_rules.md"
    return {
        "sources": [source] if default_rules else [],
        "rules": f"## 规则来源：{source}\n\n{default_rules}" if default_rules else "",
    }


@tool
def get_review_diff_summary(base: str | None = None, head: str | None = None, source_run_id: str | None = None) -> dict[str, Any]:
    """读取当前项目的本地变更。无参数优先读取当前会话上一轮写任务的 Diff。

    Args:
        base: 显式 Git 基准，例如 HEAD。没有历史变更时使用 Git HEAD。
        head: 可选 Git 目标，指定后按 base...head 比较。
        source_run_id: 用户指定的同一会话历史运行 ID，读取保存的本轮 Diff。不能与 Git ref 混用。
    """
    project_id = get_runtime_project_id()
    thread_id = get_runtime_thread_id()
    run_id = get_runtime_run_id()
    if not (project_id and thread_id and run_id):
        return {"ok": False, "error": "当前运行未绑定项目与会话，无法读取变更。"}
    if source_run_id and (base is not None or head is not None):
        return {"ok": False, "error": "请选择一个变更基线：历史运行或 Git ref。"}
    store = get_store()
    project = store.get_project(project_id)
    if project is None:
        return {"ok": False, "error": "项目不存在，无法读取变更。"}
    coverage = None
    try:
        if base is None and head is None:
            runs = _prior_runs(store, project_id, thread_id, run_id)
            if source_run_id is None:
                source_run_id = next(
                    (run["run_id"] for run in runs if run["permission_mode"] == "write" and run["started_at"]), None,
                )
            if source_run_id is not None and not any(run["run_id"] == source_run_id for run in runs):
                return {"ok": False, "error": "只能读取当前项目、当前会话中的历史变更。"}
        if source_run_id:
            summary, coverage = _saved_diff(store, source_run_id)
            source = f"运行 {source_run_id} 的变更集"
        else:
            base = base or "HEAD"
            summary = parse_unified_diff(run_project_git_diff(str(project["root_path"]), base=base, head=head), base=base, head=head)
            source = f"Git {base}...{head}" if head else f"工作区相对 Git {base}"
        evidence = review_evidence.get()
        if evidence is not None:
            evidence.remember(summary, source)
    except (OSError, RuntimeError, ValueError, UnicodeError) as exc:
        message = str(exc) if isinstance(exc, (RuntimeError, ValueError)) else "无法读取审查差异。"
        return {"ok": False, "error": message}
    files = [
        {
            "path": file.path,
            "changed_lines": list(file.changed_lines),
            "changed_lines_count": len(file.changed_lines),
        }
        for file in summary.files
    ]
    return {
        "ok": True,
        "source": source,
        "coverage_note": coverage,
        "base": summary.base,
        "head": summary.head,
        "files": files,
        "files_count": len(files),
        "raw_diff_preview": _compact_diff_for_model(summary.raw_diff),
    }


def _prior_runs(store, project_id, thread_id, run_id):
    older = []
    for run in store.list_runs(thread_id):
        if run["run_id"] == run_id:
            return list(reversed(older))
        if run["project_id"] == project_id:
            older.append(run)
    return []


def _saved_diff(store, source_run_id):
    change = store.get_change_set_for_run(source_run_id)
    if change is None or change["status"] not in {"ready", "empty"}:
        raise RuntimeError("指定运行没有完整可读的变更集。Git 项目可改用显式 ref。")
    location = change.get("baseline_kind")
    folder = contained_resource_dir(ARH_DATA_DIR / "changes", source_run_id)
    files = []
    patches = []
    skipped = []
    for row in change["files"]:
        name = row["path"]
        if row["content_kind"] != "text":
            skipped.append(name)
            files.append(DiffFile(name))
            continue
        if folder is None:
            raise RuntimeError("变更集快照文件已不可用。")
        patch = mask_secrets(diff_file(row, folder)["diff_text"] or "")
        parsed = parse_unified_diff(patch)
        files.append(next((item for item in parsed.files if item.path == name), DiffFile(name)))
        patches.append(patch)
    coverage = change.get("coverage_note")
    if skipped:
        coverage = " ".join(filter(None, (coverage, f"{len(skipped)} 个文件缺少可审查的文本差异。")))
    return DiffSummary(location or "files", None, tuple(files), "\n".join(patches)), coverage


@tool
def validate_review_finding_location(raw_diff: str, file: str, line: int | None = None) -> dict[str, Any]:
    """校验审查发现是否落在真实 diff 文件和变更行上。

    Args:
        raw_diff: unified diff 文本。通常来自 `get_review_diff_summary` 的完整 diff；
            如果只有 preview，超长 diff 场景下建议读取具体文件后把 finding 标为文件级。
        file: finding 指向的仓库内相对路径。
        line: finding 指向的新文件行号。无法定位时可以为空。
    """

    evidence = review_evidence.get()
    summary = (evidence.summary if evidence is not None else None) or parse_unified_diff(raw_diff)
    ok, message = validate_finding_location(summary, file=file, line=line)
    return {"ok": ok, "message": message}


@tool
def add_review_finding(
    file: str,
    line: int | None,
    severity: str,
    title: str,
    description: str,
) -> dict[str, str]:
    """把代码审查发现记录到本地 SQLite Store。

    Args:
        file: 问题所在文件路径，通常是仓库内相对路径。
        line: 问题所在行号；无法定位到具体行时可以为空。
        severity: 严重级别，使用 critical、high、medium、low 或 info。
        title: 简短标题，用于列表展示。
        description: 详细说明，包含风险、触发条件和建议修复方式。

    Returns:
        成功时返回 finding id 和初始状态；缺少 thread_id 时返回 error。
    """

    thread_id = get_runtime_thread_id()
    project_id = get_runtime_project_id()
    run_id = get_runtime_run_id()
    evidence = review_evidence.get()
    if get_runtime_task_kind() != "review" or not (thread_id and project_id and run_id and evidence):
        return {"status": "error", "error": "请在代码审查运行中记录发现。"}

    if severity not in {"critical", "high", "medium", "low", "info", "blocker", "major", "minor", "error", "warning"}:
        return {"status": "error", "error": f"不支持的 severity: {severity}"}

    with evidence.lock:
        if evidence.summary is None:
            return {"status": "error", "error": "请先读取本地变更或用户指定的 GitHub Pull Request。"}
        file = file.strip().replace("\\", "/").removeprefix("/project/")
        if file not in evidence.summary.changed_file_paths:
            return {"status": "error", "error": "请使用审查基线中列出的文件路径。"}
        ok, message = validate_finding_location(evidence.summary, file=file, line=line)
        if not ok:
            return {"status": "error", "error": message}
        finding_id = f"finding-{uuid.uuid4().hex}"
        try:
            get_store().add_review_finding(
                finding_id=finding_id, project_id=project_id, thread_id=thread_id, run_id=run_id,
                file=file, line=line, severity=severity, title=mask_secrets(title),
                description=f"审查基线：{evidence.source}\n\n{mask_secrets(description)}",
            )
        except StoreError as exc:
            return {"status": "error", "error": exc.message}
        evidence.sealed = True
    return {"id": finding_id, "status": "open"}


@tool
def list_review_findings(source_run_id: str | None = None) -> list[dict[str, Any]]:
    """审查时列本轮发现，其他任务可读取本会话最近的已完成审查或指定其 run_id。"""
    thread_id = get_runtime_thread_id()
    project_id = get_runtime_project_id()
    run_id = get_runtime_run_id()
    if not (thread_id and project_id and run_id):
        return [{"status": "error", "error": "当前运行未绑定会话，无法读取审查发现。"}]
    store = get_store()
    if get_runtime_task_kind() == "review" and source_run_id is None:
        source_run_id = run_id
    else:
        completed = [
            run for run in _prior_runs(store, project_id, thread_id, run_id)
            if run["task_kind"] == "review" and run["status"] == "completed"
        ]
        if source_run_id and not any(run["run_id"] == source_run_id for run in completed):
            return [{"status": "error", "error": "指定运行不是当前会话中已完成的审查。"}]
        if source_run_id is None:
            source_run_id = completed[0]["run_id"] if completed else None
    return [row for row in store.list_review_findings(thread_id) if row["run_id"] == source_run_id]


@tool
def read_review_report(path: str, source_run_id: str | None = None) -> dict[str, Any]:
    """读取同一会话最近一次已完成审查保存的 Markdown 报告，可指定历史审查 run_id。"""
    thread_id, project_id, run_id = get_runtime_thread_id(), get_runtime_project_id(), get_runtime_run_id()
    relative = Path(path.replace("\\", "/").removeprefix("/reviews/"))
    if not (thread_id and project_id and run_id) or relative.is_absolute() or relative.drive or ".." in relative.parts or relative.suffix.lower() != ".md":
        return {"ok": False, "error": "请指定当前会话中的审查报告，例如 /reviews/review.md。"}
    sources = [
        run for run in _prior_runs(get_store(), project_id, thread_id, run_id)
        if run["task_kind"] == "review" and run["status"] == "completed"
        and (source_run_id is None or run["run_id"] == source_run_id)
    ]
    try:
        for source in sources[:1]:
            folder = contained_resource_dir(ARH_DATA_DIR / "reviews", source["run_id"])
            if folder is None:
                continue
            target = folder / relative
            if not target.resolve().is_relative_to(folder) or not target.is_file():
                continue
            with target.open(encoding="utf-8") as stream:
                result = stream.read(128001)
            return {"ok": True, "run_id": source["run_id"], "text": mask_secrets(result[:128000]), "truncated": len(result) > 128000}
    except (OSError, RuntimeError, ValueError):
        return {"ok": False, "error": "审查报告不可读取，请检查文件状态。"}
    return {"ok": False, "error": "当前会话未找到该报告。可使用已保存的结构化审查发现继续。"}
