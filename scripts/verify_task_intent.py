from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import agent.tools as tools_module
from agent.core.task_intent import classify_task_kind, explicitly_requests_plan, is_read_only_task
from agent.tools import (
    add_review_finding,
    fetch_url,
    list_review_findings,
    web_search,
)


def _tool_names(tools: list[object]) -> set[str]:
    names: set[str] = set()
    for item in tools:
        names.add(getattr(item, "name", type(item).__name__))
    return names


def main() -> None:
    prompt = "先帮我解析一下整个项目的目录结构?"
    task_kind = classify_task_kind(prompt)
    if task_kind != "analysis":
        raise AssertionError(f"任务类型识别错误：{task_kind}")

    qa_prompt = "当前项目的记忆文件内容是什么？"
    qa_task_kind = classify_task_kind(qa_prompt)
    if qa_task_kind != "qa":
        raise AssertionError(f"普通问答不应进入方案或编码流程：{qa_prompt} -> {qa_task_kind}")

    coding_prompts = [
        "我想把这个项目的数据存储改为：sqlite数据库",
        "我想把这个项目的数据存储，改成sqlite",
        "把 JSON 存储迁移到 SQLite",
        "直接修改代码修复显示错误，不要提交也不要推送",
        "先读取 README.md，然后创建 summary.md",
        "请读一下 README.md 并新建一个文件",
        "把刚才读到的内容保存为 summary.md",
        "根据刚才读取的内容，改写 README.md",
        "继续，帮我把这个文件改写一下",
        "读取 /project/README.md 后改写它",
        "确认创建 /project/week5_course_record.txt",
        "Read README.md, then write the summary to summary.md",
        "把 README.md 的只读字段说明改为只写",
        "先检查为什么失败，然后修复这个错误",
    ]
    for coding_prompt in coding_prompts:
        detected = classify_task_kind(coding_prompt)
        if detected != "coding":
            raise AssertionError(f"改造类任务应识别为 coding：{coding_prompt} -> {detected}")

    tools = [
        web_search,
        fetch_url,
        add_review_finding,
        list_review_findings,
    ]
    names = _tool_names(tools)
    forbidden = {
        "clone_gitee_repo",
        "git_status",
        "commit_and_push",
        "open_gitee_pull_request",
        "publish_gitee_pr_comment",
        "get_gitee_pull_request_context",
    }
    leaked = forbidden.intersection(names).union(forbidden.intersection(set(tools_module.__all__)))
    if leaked:
        raise AssertionError(f"工具列表仍导出已移除的远程发布工具：{sorted(leaked)}")

    if classify_task_kind("请提交并推送") != "sync":
        raise AssertionError("只要求提交和推送时应识别为 sync")
    if classify_task_kind("请创建 Pull Request") != "sync":
        raise AssertionError("只要求发布时应识别为 sync")
    assert classify_task_kind("先给我一个修改接口的方案，确认后再实施") == "planning"
    for read_prompt in (
        "先给方案，等我确认后再创建 summary.md",
        "只读取 README.md，不要写入文件",
        "只读检查 README.md，然后新建一个文件",
        "创建文件的步骤是什么？",
        "告诉我如何创建 summary.md",
        "怎么修改 README.md？",
        "能否帮我解释如何修复这个错误？",
        "请说明如何修改这个文件，只给建议",
        "如何执行 git push？",
        "怎么修改 README.md 并提交代码？",
        "How do I read sample.txt and write it to summary.md?",
    ):
        assert is_read_only_task(classify_task_kind(read_prompt)), read_prompt
    assert classify_task_kind("只读查看当前项目，顺便判断能否执行 git pull") in {"qa", "inspect", "analysis", "planning"}
    assert not explicitly_requests_plan("继续上一次任务，先检查已执行的步骤。")
    coding_prompt = __import__("agent.prompt", fromlist=["get_system_prompt"]).get_system_prompt("coding")
    if "gitee" in coding_prompt.lower() or "open_gitee" in coding_prompt:
        raise AssertionError("编码提示词仍包含旧平台发布流程")
    print("task intent verification passed")


if __name__ == "__main__":
    main()
