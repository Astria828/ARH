from __future__ import annotations

"""任务判断与会话摘要。

这里保留方案确认、方案修订和用户内容组装。这些函数不读取仓库地址。
按项目提交、排队、取消和事件流由后续运行管理实现。旧的仓库任务入口已经移除。
"""

from contextlib import ExitStack
from typing import Any

from agent.core.cancellation import Cancellation
from agent.core.checkpoint_history import confirmed_run_context
from agent.core.graph import get_store
from agent.core.model import ModelContext, make_main_model
from agent.core.repo_memory import is_memory_tool_path
from agent.core.streaming_runtime import run_agent_with_event_stream
from agent.reviewer_diff import ReviewEvidence, review_evidence
from agent.server import get_agent


def run_agent_task(
    *,
    run: dict[str, Any],
    previous_run_id: str | None,
    model_context: ModelContext,
    cancellation: Cancellation,
    event_sink,
    content: str,
) -> str:
    """Run a fresh graph using only the accepted model context and confirmed history."""
    cancellation.check()
    store = get_store()
    run_id, thread_id = run["run_id"], run["thread_id"]
    history = _confirmed_history(store, previous_run_id)
    config = {"configurable": {
        "thread_id": run_id, "business_thread_id": thread_id, "run_id": run_id,
        "project_id": run["project_id"], "task_kind": run["task_kind"],
        "__is_for_execution__": True,
    }}
    model = make_main_model(model_context)
    with ExitStack() as stack:
        if run["task_kind"] == "review":
            stack.callback(review_evidence.reset, review_evidence.set(ReviewEvidence()))
        if model.http_client is not None:
            stack.callback(model.http_client.close)
            stack.enter_context(cancellation.resource(model.http_client.close))
        runnable = get_agent(config, model_context=model_context, main_model=model, event_sink=event_sink)
        output = run_agent_with_event_stream(
            agent=runnable, thread_id=thread_id, run_id=run_id, content=content,
            task_kind=run["task_kind"], event_sink=event_sink,
            history=history, checkpoint_key=run_id,
        )
    return _extract_final_assistant_text(output["messages"])


def _confirmed_history(store, previous_run_id):
    if not previous_run_id:
        return []
    snapshot = store.get_run_event_snapshot(previous_run_id)
    history = confirmed_run_context(previous_run_id)
    if not history:
        history = [
            {"role": "user" if event["author"] == "user" else "assistant", "content": event["content"]}
            for event in snapshot["events"]
            if event["step_id"].startswith("message:") and event.get("complete") and event.get("content")
        ]
    include_tool_outputs = not any(item["role"] == "assistant" for item in history)
    for event in snapshot["events"]:
        if event["kind"] == "plan_ready" and event.get("plan_text"):
            history.append({"role": "assistant", "content": "上轮方案：\n" + event["plan_text"]})
        if event.get("result_unknown") or (event["kind"] == "tool_end" and event.get("status") == "failed"):
            history.append({"role": "assistant", "content": (
                f"上轮步骤 {event.get('name', '工具')} 未确认成功。先核查项目或远程结果，再决定是否执行。"
            )})
        if (
            include_tool_outputs and event["kind"] == "tool_end" and event.get("output")
            and not is_memory_tool_path(event.get("file_path"))
            and "/memories" not in str(event.get("input", ""))
        ):
            history.append({"role": "assistant", "content": f"上轮工具结果：{str(event['output'])[:2000]}"})
    return [{**message, "content": message["content"][:4000]} for message in history[-16:]]


def _message_content_to_text(content: Any) -> str:
    """把 LangChain message.content 规整成可展示文本。

    LangChain/DeepAgents 的 message.content 可能是普通字符串，也可能是多模态
    content block 列表。runtime 在提取最终回答、技术方案和记忆摘要时，只需要
    文本部分，所以这里统一转换，避免每个调用点重复兼容不同消息结构。
    """

    if isinstance(content, str):
        # 最常见情况：普通文本消息。
        return content.strip()
    if isinstance(content, list):
        # 多模态或 content block 消息：只提取文本块，忽略图片、工具块等非正文内容。
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text))
        return "\n".join(part.strip() for part in parts if part and part.strip()).strip()
    return str(content).strip() if content is not None else ""


def _extract_final_assistant_text(messages: list[dict[str, Any]]) -> str:
    """提取 DeepAgent 最后一条 assistant/ai 消息作为用户可见回答。

    任务结束后，仓库记忆更新只需要最终总结，不应该把中间工具消息、todo 状态或
    调试事件写进长期记忆。因此这里从后往前找最后一条有正文的 AI/assistant 消息。
    """

    for message in reversed(messages):
        message_type = str(message.get("type") or "").lower()
        if message_type not in {"ai", "assistant"}:
            continue
        text = _message_content_to_text(message.get("content"))
        if text:
            return text
    return ""


def _extract_best_plan_text(messages: list[dict[str, Any]]) -> str:
    """从多条 assistant 消息中提取最完整的技术方案。

    DeepAgents 有时会把“完整方案”和“是否确认实施该方案？”拆成不同 assistant
    消息。如果只取最后一条，前端就只剩确认句。方案任务应优先选择包含方案关键词
    且篇幅最长的 assistant 消息；没有命中时再退回最长 assistant 消息。

    这个函数只用于兜底校验和仓库记忆更新。前端实时展示不依赖它，前端看到的正文
    来自 streaming_runtime.py 对 DeepAgents V3 文本 chunk 的实时消费。
    """

    candidates: list[str] = []
    for message in messages:
        message_type = str(message.get("type") or "").lower()
        if message_type not in {"ai", "assistant"}:
            continue
        text = _message_content_to_text(message.get("content"))
        if text:
            candidates.append(text)
    if not candidates:
        return ""

    plan_keywords = [
        "方案",
        "技术方案",
        "修复技术方案",
        "实施步骤",
        "修复依据",
        "验证方案",
        "风险",
        "涉及模块",
        "数据结构",
        "是否确认实施该方案",
    ]
    plan_candidates = [
        text for text in candidates if any(keyword in text for keyword in plan_keywords)
    ]
    selected_pool = plan_candidates or candidates
    return max(selected_pool, key=len).strip()


def _build_agent_user_content(
    *,
    task_kind: str,
    prompt: str,
    display_prompt: str | None = None,
    approved_plan: str | None = None,
) -> str:
    """构造发送给 DeepAgent 的用户内容。不附带仓库地址，也不要求自动发布。

    `display_prompt` 是用户真正输入的文本。确认实施时，`prompt` 是还原后的开发需求。
    """

    visible_prompt = (display_prompt or prompt).strip()
    if task_kind == "coding":
        plan_instruction = ""
        if approved_plan:
            plan_instruction = (
                "\n\n用户已经确认以下技术方案，请按该方案实施；"
                f"如执行中发现必要调整，请在最终总结中说明：\n{approved_plan}"
            )
        task_instruction = (
            "这是开发实现任务。请在当前本地项目中修改代码并验证。"
            "不要自动 commit、push 或创建 Pull Request。"
            f"{plan_instruction}"
        )
    elif task_kind == "sync":
        task_instruction = (
            "只执行用户在本条消息明确指定的 Git 或 GitHub 操作。"
            "目标不清楚时先询问。上轮远程写入结果待核查时先读取现状，不能自动重发。"
        )
    else:
        task_instruction = (
            "这是只读任务。涉及多个步骤时，可用 write_todos 记录进度；"
            "可以读取项目，但禁止修改文件、提交、push 或创建 Pull Request；"
            "完成后直接用中文回答用户问题。"
        )
    return (
        f"用户可见输入：\n{visible_prompt}\n\n"
        "内部执行上下文：以下内容用于 Agent 判断和执行，不要原样展示为用户输入。\n\n"
        f"任务类型：{task_kind}\n\n"
        f"用户任务：\n{prompt}\n\n"
        f"{task_instruction}"
    )


def _build_plan_user_content(
    *,
    prompt: str,
    previous_plan: str | None = None,
    revision_prompt: str | None = None,
) -> str:
    """构造生成技术方案的只读任务内容。不附带仓库地址。"""

    plan_rules = (
        "请只生成技术方案，不要修改文件、不要提交、不要 push、不要创建 Pull Request。\n"
        "方案必须使用中文 Markdown，建议包含：\n"
        "1. 需求理解\n"
        "2. 涉及模块和需要阅读的文件\n"
        "3. 数据结构、接口或页面变化\n"
        "4. 具体实施步骤\n"
        "5. 验证方案\n"
        "6. 风险点和需要用户确认的事项\n"
        "最后必须单独输出一句：是否确认实施该方案？"
    )
    if previous_plan and revision_prompt:
        return (
            f"原始用户需求：\n{prompt}\n\n"
            f"上一版技术方案：\n{previous_plan}\n\n"
            f"用户新的修改要求：\n{revision_prompt}\n\n"
            "请基于上一版方案和新的修改要求，重新输出一份完整的新技术方案。\n"
            "不要只输出差异说明，不要只回答新增部分；必须把修订后的完整方案重新组织出来。\n"
            f"{plan_rules}"
        )
    return f"用户需求：\n{prompt}\n\n{plan_rules}"


def _is_plan_revision_prompt(prompt: str) -> bool:
    """判断用户是否明确要求修改上一版技术方案。

    这里必须比任务分类更严格。原因是当前会话中可能存在一份“等待确认”的方案，
    但用户后续输入不一定是在修改方案，也可能只是普通问答，例如：
    “当前项目的记忆文件内容是什么？”。这类问题不能因为历史里有待确认方案，
    就被强行改写成“重新生成技术方案”。

    换句话说：只有用户明确表达“修改/补充/重新生成方案”时，才会触发方案修订。
    这能避免历史中的待确认方案劫持后续普通问答。
    """

    # 方案修订属于高影响路由，只接受明确关键词，不做模糊猜测。
    normalized = " ".join((prompt or "").lower().split())
    revision_markers = [
        "修改方案",
        "调整方案",
        "重新设计方案",
        "重新生成方案",
        "重新输出方案",
        "再生成新的方案",
        "生成新的方案",
        "修订方案",
        "补充方案",
        "完善方案",
        "改一下方案",
        "改一下这个方案",
        "按这个要求修改方案",
        "基于上一版方案",
        "上一版方案",
        "原来的方案",
        "这个方案里面",
        "方案中增加",
        "方案里增加",
    ]
    return any(marker in normalized for marker in revision_markers)


def _revision_source_prompt(*, previous_source_prompt: str, revision_prompt: str) -> str:
    """把原始需求和本次修订要求合并成新版方案的 source_prompt。

    source_prompt 是后续 coding 阶段还原完整任务目标的依据。多次修改方案时，
    这里会把补充要求追加到原始需求后面，避免后续实施阶段丢失用户逐轮补充的信息。
    """

    revision_prompt = revision_prompt.strip()
    if not revision_prompt:
        return previous_source_prompt
    if "补充/修改要求：" in previous_source_prompt:
        return f"{previous_source_prompt.rstrip()}\n- {revision_prompt}"
    return f"{previous_source_prompt.rstrip()}\n\n补充/修改要求：\n- {revision_prompt}"
