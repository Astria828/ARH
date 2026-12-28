from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.core.graph import get_checkpointer
from agent.core.repo_memory import is_memory_tool_path

logger = logging.getLogger("agent.checkpoint_history")


def confirmed_run_context(run_id: str) -> list[dict[str, str]]:
    """Extract text and completed tool results without restoring graph instructions."""
    messages = _delta_messages_from_checkpoint(run_id)
    confirmed = []
    seen = set()
    tool_calls = set()
    for message in messages:
        message_id = getattr(message, "id", None)
        if message_id and message_id in seen:
            continue
        if message_id:
            seen.add(message_id)
        text = _content_to_text(getattr(message, "content", None))
        if isinstance(message, HumanMessage) and text:
            confirmed.append({"role": "user", "content": _extract_user_prompt(text)})
        elif isinstance(message, AIMessage):
            tool_calls.update(
                call["id"] for call in message.tool_calls if call.get("id") and not any(
                    is_memory_tool_path(call["args"].get(key)) for key in ("file_path", "path")
                )
            )
            if text and not message.tool_calls:
                confirmed.append({"role": "assistant", "content": text})
        elif isinstance(message, ToolMessage) and message.tool_call_id in tool_calls and text:
            # A description of an observed result is safe to pass without an executable tool call.
            confirmed.append({"role": "assistant", "content": f"上轮工具结果：{text[:2000]}"})
    return confirmed


def _content_to_text(content: Any) -> str:
    """把 LangChain message.content 转成普通文本。

    DeepSeek / OpenAI 兼容模型在 LangChain 1.x 中可能返回字符串，也可能返回
    content block 列表，例如 `[{"type": "text", "text": "..."}]`。这里统一抽取
    text 字段，避免前端看到 Python 对象 repr。
    """

    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text))
        return "\n".join(part.strip() for part in parts if part and part.strip()).strip()
    return str(content).strip()


def _delta_messages_from_checkpoint(thread_id: str) -> list[Any]:
    """读取某个 thread 的 messages 通道历史。

    `SqliteSaver.get_tuple()` 的最新快照不一定直接包含 `channel_values["messages"]`。
    DeepAgents / LangGraph 新版本会把通道历史保存在 delta channel 里，所以这里使用
    `get_delta_channel_history(config, channels=["messages"])` 读取 seed + writes。

    注意：seed 是一个基础快照，writes 是后续增量。不同版本可能重复返回同一条消息，
    后续会按 role/content/message_id 去重。
    """

    checkpointer = get_checkpointer()
    config = {"configurable": {"thread_id": thread_id}}
    try:
        history = checkpointer.get_delta_channel_history(config=config, channels=["messages"])
    except Exception:
        logger.exception("读取 checkpoint messages 通道失败：thread_id=%s", thread_id)
        return []

    channel_history = history.get("messages") if isinstance(history, dict) else None
    if not isinstance(channel_history, dict):
        return []

    messages: list[Any] = []
    seed = channel_history.get("seed")
    seed_value = getattr(seed, "value", None)
    if isinstance(seed_value, list):
        messages.extend(seed_value)

    writes = channel_history.get("writes")
    if isinstance(writes, list):
        for write in writes:
            if not isinstance(write, tuple) or len(write) < 3:
                continue
            value = write[2]
            if isinstance(value, list):
                messages.extend(value)
            elif value is not None:
                messages.append(value)

    return messages


def _extract_user_prompt(text: str) -> str:
    """从 runtime 包装后的 HumanMessage 中还原用户原始输入。

    后端发给 Agent 的用户内容会包含任务类型和执行规则。
    已经落在历史里的旧消息可能还带有「Gitee 仓库地址」标记，这里只用来切出用户原文。
    前端历史不应该展示这些内部包装文本，只展示用户在输入框里写的原始需求。
    """

    normalized = text.strip()
    if not normalized:
        return ""

    # 还原用户最初输入的内容，避免把补充给模型的执行指令带到下一轮历史。
    if "用户可见输入：" in normalized:
        tail = normalized.split("用户可见输入：", 1)[1].strip()
        stop_patterns = [
            "\n\n内部执行上下文：",
            "\n\nGitee 仓库地址：",
            "\n\n任务类型：",
            "\n\n用户任务：",
        ]
        for stop in stop_patterns:
            if stop in tail:
                tail = tail.split(stop, 1)[0].strip()
        return tail

    # 先处理“用户新的修改要求”，因为修订方案的 HumanMessage 往往同时包含
    # “原始用户需求”“上一版技术方案”“用户新的修改要求”。如果先匹配“用户需求”，
    # 会误把后面的大段内部包装内容也当成用户输入展示到网页历史里。
    if "用户新的修改要求：" in normalized:
        tail = normalized.rsplit("用户新的修改要求：", 1)[1].strip()
        # “用户新的修改要求”后面还会拼接专门给方案 Agent 的内部规则。
        # 这些规则只用于约束模型，不属于用户在输入框里的原始问题，不能展示到网页。
        stop_patterns = [
            "\n\n请基于上一版方案",
            "\n\n不要只输出差异说明",
            "\n\n请只生成技术方案",
            "\n\n方案必须使用中文 Markdown",
            "\n\n最后必须单独输出一句",
        ]
        for stop in stop_patterns:
            if stop in tail:
                tail = tail.split(stop, 1)[0].strip()
        return tail

    markers = ["用户任务：", "原始用户需求：", "用户需求："]
    for marker in markers:
        if marker not in normalized:
            continue
        tail = normalized.split(marker, 1)[1].strip()
        stop_patterns = [
            "\n\n这是只读任务",
            "\n\n这是开发实现任务",
            "\n\n请只生成技术方案",
            "\n\n用户已经确认以下技术方案",
            "\n\n任务类型：",
        ]
        for stop in stop_patterns:
            if stop in tail:
                tail = tail.split(stop, 1)[0].strip()
        return tail

    return normalized
