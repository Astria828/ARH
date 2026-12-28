from __future__ import annotations

"""DeepAgents V3 事件流适配层。

runtime.py 负责决定“跑什么任务”，server.py 负责创建“具备哪些能力的 Agent”，
而本文件只负责一件事：把 DeepAgents 官方 `stream_events(version="v3")` 输出的
raw protocol events 转换成调用方可以推给前端的事件。

设计目标：
- 非空 assistant 文本按 token/chunk 实时展示，不能等最终 output 一次性出现。
- `write_todos` 工具调用要转换为结构化任务计划，方便前端显示进度列表。
- 工具消息和子 Agent 生命周期只做简洁记录，避免页面被大量底层细节淹没。
- 每轮 run 使用独立 run_id，防止多轮对话互相覆盖。
"""

import logging
import json
import re
from threading import RLock, Timer
from collections.abc import Callable, Iterable
from typing import Any

from langchain_core.messages import BaseMessage

from agent.core.middleware.run_limits import AgentRunLimitTracker
from agent.backends.permissions import mask_secrets
from agent.core.cancellation import check_cancelled

logger = logging.getLogger("agent.run.streaming")

# 由 FastAPI SSE 层传入的事件回调。
# streaming_runtime 不直接依赖 Response/EventSource，只把解析出的业务事件往外抛。
StreamEventSink = Callable[[str, dict[str, Any]], None]


def _safe_attr(value: Any, name: str, default: Any = None) -> Any:
    """安全读取官方流对象字段。

    Deep Agents / LangGraph 的 v3 streaming 协议还带有 experimental 提示，
    不同小版本的字段可能是属性，也可能是轻量对象方法。这里统一容错读取，
    避免某个字段缺失时直接打断整个 Agent 任务。
    """

    try:
        return getattr(value, name, default)
    except Exception:
        return default


def _safe_field(value: Any, name: str, default: Any = None) -> Any:
    """兼容官方事件对象和普通 dict。"""

    if isinstance(value, dict):
        return value.get(name, default)
    return _safe_attr(value, name, default)


def _stringify(value: Any, *, limit: int = 1200) -> str:
    """把事件对象中的输入、输出压缩成适合前端展示的短文本。

    前端步骤区只需要告诉讲课学员“正在做什么”，不应该塞入大段 token、
    大段文件内容或未脱敏的异常。真正的详细排查仍看后端日志。
    """

    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    else:
        text = repr(value)
    text = mask_secrets(text)
    if len(text) > limit:
        return f"{text[:limit]}..."
    return text


def _event_payloads(event: Any) -> list[Any]:
    """从 raw protocol event 中取出 params.data。

    官方文档中的 messages 事件形态是 `event["params"]["data"][0]`。
    实际小版本中 data 可能是单个 dict，也可能是 list，这里统一规整成列表。
    """

    if not isinstance(event, dict):
        return []
    params = event.get("params")
    if not isinstance(params, dict):
        return []
    data = params.get("data")
    if data is None:
        return []
    if isinstance(data, list):
        # 一些版本直接把 payload 列表放在 data 中。
        return data
    if isinstance(data, tuple):
        # LangGraph v3 的真实 messages 事件形态通常是：
        # params.data = (payload, metadata)。第 0 项才是 content-block-delta 等正文事件。
        return [data[0]] if data else []
    # 单个 payload 也统一包装成 list，调用方就不用关心 data 的具体形态。
    return [data]


def _text_delta_from_event(event: Any) -> str:
    """按官方 raw event 协议提取正文 token。

    Deep Agents 文档建议 UI 需要精确流式正文时直接读取 raw protocol events：
    method=messages、event=content-block-delta、delta.type=text-delta。
    """

    if not isinstance(event, dict) or event.get("method") != "messages":
        return ""
    deltas: list[str] = []
    for payload in _event_payloads(event):
        if not isinstance(payload, dict):
            continue
        if payload.get("event") != "content-block-delta":
            continue
        block = payload.get("delta") or {}
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text-delta":
            # 只有 text-delta 是用户可见正文；工具调用参数、metadata 不在这里展示。
            deltas.append(str(block.get("text") or ""))
    return "".join(deltas)


def _text_block_marker_from_event(event: Any) -> tuple[str, int | None] | None:
    """识别 raw messages 中的文本块边界。

    DeepAgents v3 会把 assistant 的一次回复拆成若干 content block。只有
    `content-block-delta/text-delta` 真正携带 token，但 `content-block-start` 和
    `content-block-finish` 能告诉我们“这一段 assistant 文本开始/结束了”。这里返回：

    - `("start", index)`：新的文本块开始，后续 token 应进入新的 AIMessage。
    - `("finish", index)`：当前文本块结束，后续非空文本应开启下一条 AIMessage。

    不同小版本的 payload 字段可能略有差异，所以只做保守识别；识别不到时返回 None，
    调用方会继续把 token 归入当前文本块。
    """

    payload = _message_event_payload(event)
    if not isinstance(payload, dict):
        return None

    event_name = str(payload.get("event") or "")
    index_value = payload.get("index")
    try:
        block_index = int(index_value) if index_value is not None else None
    except (TypeError, ValueError):
        block_index = None

    if event_name == "content-block-start":
        # 文本块开始时，后续 delta 应该进入新的 AIMessage。
        content = payload.get("content")
        if isinstance(content, dict):
            content_type = str(content.get("type") or "")
            if content_type in {"text", "text_delta", "output_text"}:
                return "start", block_index
        # 有些版本的 text block start 不带 content.type；只要不是工具调用块，就按文本块处理。
        if not isinstance(content, dict) or str(content.get("type") or "") not in {"tool_call", "tool_call_chunk"}:
            return "start", block_index

    if event_name == "content-block-finish":
        # 文本块结束时，当前累计文本必须最后刷新一次，避免尾部内容丢失。
        content = payload.get("content")
        if isinstance(content, dict) and str(content.get("type") or "") in {"tool_call", "tool_call_chunk"}:
            return None
        return "finish", block_index

    return None


def _message_event_payload(event: Any) -> dict[str, Any] | None:
    """读取 raw messages 事件中的第一个 payload。"""

    if not isinstance(event, dict) or event.get("method") != "messages":
        return None
    for payload in _event_payloads(event):
        if isinstance(payload, dict):
            return payload
    return None


def _tool_chunk_from_message_event(event: Any) -> dict[str, Any] | None:
    """从 raw messages 事件中读取工具调用 chunk。

    当前 DeepAgents 版本会把工具调用参数作为 message content block 输出：
    content-block-delta -> delta.type=block-delta -> fields.type=tool_call_chunk。
    write_todos 的 JSON 参数会以 fields.args 逐步增长。
    """

    payload = _message_event_payload(event)
    if not payload:
        return None

    if payload.get("event") == "content-block-start":
        content = payload.get("content")
        if isinstance(content, dict) and content.get("type") == "tool_call_chunk":
            return content

    if payload.get("event") == "content-block-delta":
        delta = payload.get("delta")
        if isinstance(delta, dict) and delta.get("type") == "block-delta":
            fields = delta.get("fields")
            if isinstance(fields, dict) and fields.get("type") == "tool_call_chunk":
                return fields

    if payload.get("event") == "content-block-finish":
        content = payload.get("content")
        if isinstance(content, dict) and content.get("type") == "tool_call":
            return content

    return None


def _tool_call_from_event(event: Any) -> Any | None:
    """尽量从 raw tool_calls event 中提取工具调用对象。

    工具事件在不同 DeepAgents 小版本中的字段可能不完全一致；本函数只做保守解析。
    解析不到时返回 None。
    """

    if not isinstance(event, dict) or event.get("method") != "tool_calls":
        return None
    for payload in _event_payloads(event):
        if isinstance(payload, dict):
            return payload
        if payload is not None:
            return payload
    return None


def _subagent_from_event(event: Any) -> Any | None:
    """尽量从 raw subagents event 中提取子智能体对象。"""

    if not isinstance(event, dict) or event.get("method") != "subagents":
        return None
    for payload in _event_payloads(event):
        if payload is not None:
            return payload
    return None


def _normalize_todo_status(status: Any) -> str:
    """把 DeepAgents / LangChain 的 todo 状态规整为前端支持的三种状态。"""

    text = str(status or "pending").lower()
    if text in {"in_progress", "in-progress", "active", "doing"}:
        return "in_progress"
    if text in {"completed", "complete", "done"}:
        return "completed"
    return "pending"


def _extract_todos(tool_call: Any) -> list[dict[str, str]]:
    """从 write_todos 官方 tool_call 中提取任务清单。"""

    call_input = _safe_field(tool_call, "input")
    if call_input is None:
        call_input = _safe_field(tool_call, "args")
    if isinstance(call_input, str):
        try:
            # 官方最终 tool_call 往往会给完整 JSON 字符串。
            call_input = json.loads(call_input)
        except ValueError:
            # 如果不是 JSON，就退化成一个普通 pending todo，避免任务计划完全不可见。
            return [{"content": call_input, "status": "pending"}] if call_input.strip() else []

    raw_todos: Any
    if isinstance(call_input, dict):
        raw_todos = call_input.get("todos") or call_input.get("items") or []
    else:
        raw_todos = call_input

    if not isinstance(raw_todos, list):
        return []

    todos: list[dict[str, str]] = []
    for item in raw_todos:
        if isinstance(item, str):
            # 兼容极简 ["做 A", "做 B"] 形式。
            content = item.strip()
            status = "pending"
        elif isinstance(item, dict):
            # DeepAgents write_todos 标准形态一般是 {"content": "...", "status": "..."}。
            content = str(item.get("content") or item.get("task") or item.get("title") or "").strip()
            status = _normalize_todo_status(item.get("status"))
        else:
            content = str(item).strip()
            status = "pending"
        if content:
            todos.append({"content": content, "status": status})
    return todos


def _record_write_todos(
    thread_id: str,
    run_id: str,
    tool_call: Any,
    index: int,
    *,
    event_sink: StreamEventSink | None = None,
) -> bool:
    """只把 DeepAgents 内置 write_todos 转成结构化任务清单事件。"""

    tool_name = str(_safe_field(tool_call, "tool_name", "") or _safe_field(tool_call, "name", "") or "")
    if tool_name != "write_todos":
        return False
    todos = _extract_todos(tool_call)
    if not todos:
        return True
    call_id = str(_safe_field(tool_call, "id", "") or _safe_field(tool_call, "tool_call_id", "") or index)
    _record_todos(
        thread_id,
        run_id,
        call_id,
        todos,
        status="completed",
        event_sink=event_sink,
    )
    return True


def _decode_json_string_fragment(value: str) -> str:
    """解码正则截取出的 JSON 字符串片段。"""

    try:
        return json.loads(f'"{value}"')
    except ValueError:
        return value


def _todos_from_args_text(args_text: str) -> list[dict[str, str]]:
    """从 write_todos 的参数文本中提取已形成的 todo。

    args_text 在 raw chunk 中经常是“不完整但逐步增长”的 JSON 字符串。完整时直接
    json.loads；不完整时用保守正则提取已经闭合的 content/status 对象，让前端能更早
    看到任务计划逐项出现。
    """

    if not args_text.strip():
        return []
    try:
        parsed = json.loads(args_text)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict):
        # JSON 已经完整时，复用标准提取逻辑。
        return _extract_todos({"input": parsed})

    todos: list[dict[str, str]] = []
    pattern = re.compile(
        r'\{\s*"content"\s*:\s*"(?P<content>(?:\\.|[^"\\])*)"\s*,\s*"status"\s*:\s*"(?P<status>[^"]*)"',
        re.DOTALL,
    )
    for match in pattern.finditer(args_text):
        # JSON 尚未闭合时，只提取已经完整出现的 todo 对象。
        content = _decode_json_string_fragment(match.group("content")).strip()
        status = _normalize_todo_status(match.group("status"))
        if content:
            todos.append({"content": content, "status": status})
    return todos


def _record_todos(
    thread_id: str,
    run_id: str,
    call_id: str,
    todos: list[dict[str, str]],
    *,
    status: str,
    event_sink: StreamEventSink | None = None,
) -> None:
    """写入结构化任务计划事件。"""

    if not todos:
        return
    if event_sink is not None:
        # 立即推给前端，让任务计划列表在工具调用参数逐步生成时也能更新。
        event_sink(
            "todo_delta",
            {
                "message_id": f"{thread_id}-live-plan-{run_id}",
                "run_id": run_id,
                "todos": todos,
            },
        )


def _message_dict(message: Any) -> dict[str, Any]:
    """把最终输出中的 LangChain 消息对象转换为普通字典。"""

    if isinstance(message, BaseMessage):
        return {"type": message.type, "content": message.content}
    return {"type": type(message).__name__, "content": str(message)}


def _messages_from_output(output: Any) -> list[dict[str, Any]]:
    """从 stream.output 中提取最终 messages。

    官方 Deep Agents 返回值通常是 `{"messages": [...]}`；为了课程版稳定运行，
    这里也兼容对象属性和其它返回结构。
    """

    if isinstance(output, dict):
        messages = output.get("messages") or []
    else:
        messages = _safe_attr(output, "messages", []) or []
    if not isinstance(messages, Iterable) or isinstance(messages, (str, bytes)):
        return []
    return [_message_dict(message) for message in messages]


def _record_assistant_stream_message(
    thread_id: str,
    run_id: str,
    index: int,
    text: str,
    *,
    event_sink: StreamEventSink | None = None,
    complete: bool = False,
) -> None:
    """把某一段非空 assistant 文本写成独立的前端事件。

    `stream:{run_id}:assistant:{index}` 表示运行过程中第 index 段 assistant 文本。
    前端会把不同 index 展示成不同的
    AIMessage，因此 Todo 后面的“正在说明/总结/代码处理过程”不会互相覆盖。
    """

    if not text.strip():
        return
    if event_sink is not None:
        message_id = f"{thread_id}-live-assistant-{run_id}-{index}"
        # message_start 保证前端先创建一条 AIMessage 容器，再接收 text_delta。
        event_sink(
            "message_start",
            {
                "message_id": message_id,
                "author": "agent",
                "run_id": run_id,
                "assistant_index": str(index),
            },
        )
        event_sink(
            "text_delta",
            {
                "message_id": message_id,
                "run_id": run_id,
                "assistant_index": str(index),
                "content": text,
                # replace 表示这里传的是“当前累计全文”，不是单 token 增量。
                # 前端应整体替换该 message 的内容，避免重复拼接。
                "mode": "replace",
                "complete": complete,
            },
        )


def _tool_event_from_raw(event: Any) -> dict[str, Any] | None:
    """读取 raw tools 生命周期事件。"""

    if not isinstance(event, dict) or event.get("method") != "tools":
        return None
    params = event.get("params")
    if not isinstance(params, dict):
        return None
    data = params.get("data")
    return data if isinstance(data, dict) else None


class _AssistantBuffer:
    def __init__(self, thread_id, run_id, event_sink):
        self.thread_id, self.run_id = thread_id, run_id
        self.sink = event_sink
        self.lock = RLock()
        self.index = 0
        self.text = ""
        self.published = 0
        self.open = False
        self.timer = None
        self.error = None

    def start(self):
        self.finish(complete=True)
        self.index += 1
        self.open = True

    def append(self, delta):
        with self.lock:
            if not self.open:
                self.start()
            self.text += delta
            if not self.published or len(self.text) - self.published >= 200:
                self._publish(False)
            elif self.timer is None and self.sink is not None:
                timer = Timer(0.5, lambda: self._publish_timed(timer))
                timer.daemon = True
                self.timer = timer
                timer.start()

    def _publish_timed(self, timer):
        with self.lock:
            if self.timer is timer:
                try:
                    self._publish(False)
                except Exception as exc:
                    self.error = exc

    def _publish(self, complete):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.text and (complete or self.published != len(self.text)):
            _record_assistant_stream_message(
                self.thread_id, self.run_id, self.index, self.text,
                event_sink=self.sink, complete=complete,
            )
            self.published = len(self.text)

    def finish(self, *, complete):
        with self.lock:
            self._publish(complete)
            self.text = ""
            self.published = 0
            self.open = False


def _consume_raw_event_stream(
    *,
    stream: Any,
    thread_id: str,
    run_id: str,
    task_kind: str | None = None,
    event_sink: StreamEventSink | None = None,
) -> tuple[int, int]:
    """按官网 raw protocol event 消费 DeepAgents 输出。

    这个函数解决“技术方案正文只能最终一次性展示”的问题：
    1. 直接读取 `method=messages` 的 `content-block-delta/text-delta`，把累计正文写入
       `stream:message`，前端 SSE 会持续拿到越来越完整的 Markdown 正文。
    2. 同时继续读取 `method=tool_calls` 和 `method=subagents`，保留 write_todos 任务计划、
       工具步骤和子 Agent 生命周期展示。

    如果某个 DeepAgents 小版本没有在 raw event 中暴露 tool_calls，write_todos
    只有 raw tool_calls 可见时才会出现。
    """

    tool_call_index = 0
    subagent_index = 0
    assistant = _AssistantBuffer(thread_id, run_id, event_sink)
    write_todo_args_by_call: dict[str, str] = {}
    write_todo_last_payload_by_call: dict[str, str] = {}
    saw_write_todos = False
    limit_tracker = AgentRunLimitTracker(task_kind=task_kind)

    try:
        for event in stream:
            check_cancelled()
            # 每个 raw event 都先交给保护器计数。它可以识别模型调用过多、工具循环等异常。
            limit_tracker.observe_event(event)
            if isinstance(event, dict) and event.get("method") == "messages" and event.get("params", {}).get("namespace"):
                continue
            marker = _text_block_marker_from_event(event)
            if marker is not None:
                marker_kind, _block_index = marker
                if marker_kind == "start":
                    assistant.start()
                else:
                    assistant.finish(complete=True)
                continue

            delta = _text_delta_from_event(event)
            if delta:
                assistant.append(delta)
                continue

            tool_chunk = _tool_chunk_from_message_event(event)
            if tool_chunk is not None:
                tool_name = str(tool_chunk.get("name") or "")
                if tool_name == "write_todos":
                    # write_todos 的参数本身就是任务清单，因此要尽早解析出来给前端展示。
                    saw_write_todos = True
                    call_id = str(tool_chunk.get("id") or tool_chunk.get("tool_call_id") or "write_todos")
                    args = tool_chunk.get("args")
                    if isinstance(args, dict):
                        # 完整 dict：通常代表工具调用参数已经完整。
                        todos = _extract_todos({"input": args})
                        payload_text = json.dumps(todos, ensure_ascii=False)
                        if payload_text != write_todo_last_payload_by_call.get(call_id):
                            _record_todos(
                                thread_id,
                                run_id,
                                call_id,
                                todos,
                                status="completed",
                                event_sink=event_sink,
                            )
                            write_todo_last_payload_by_call[call_id] = payload_text
                    elif isinstance(args, str):
                        # 字符串 chunk：JSON 可能还没闭合，用正则提取已完整的 todo。
                        write_todo_args_by_call[call_id] = args
                        todos = _todos_from_args_text(args)
                        payload_text = json.dumps(todos, ensure_ascii=False)
                        if todos and payload_text != write_todo_last_payload_by_call.get(call_id):
                            _record_todos(
                                thread_id,
                                run_id,
                                call_id,
                                todos,
                                status="in_progress",
                                event_sink=event_sink,
                            )
                            write_todo_last_payload_by_call[call_id] = payload_text
                continue

            tool_call = _tool_call_from_event(event)
            if tool_call is not None:
                # 老版本/其它事件流形态可能把工具调用放在 method=tool_calls。
                tool_call_index += 1
                if _record_write_todos(thread_id, run_id, tool_call, tool_call_index, event_sink=event_sink):
                    saw_write_todos = True
                    continue
                continue

            tool_event = _tool_event_from_raw(event)
            if tool_event is not None:
                # method=tools 是另一种工具生命周期事件。这里主要用于补充 write_todos 状态。
                tool_name = str(tool_event.get("tool_name") or "")
                if tool_name == "write_todos":
                    saw_write_todos = True
                    call_id = str(tool_event.get("tool_call_id") or "write_todos")
                    tool_input = tool_event.get("input")
                    if isinstance(tool_input, dict):
                        todos = _extract_todos({"input": tool_input})
                        payload_text = json.dumps(todos, ensure_ascii=False)
                        if todos and payload_text != write_todo_last_payload_by_call.get(call_id):
                            event_status = "completed" if tool_event.get("event") == "tool-finished" else "in_progress"
                            _record_todos(
                                thread_id,
                                run_id,
                                call_id,
                                todos,
                                status=event_status,
                                event_sink=event_sink,
                            )
                            write_todo_last_payload_by_call[call_id] = payload_text
                continue

            subagent = _subagent_from_event(event)
            if subagent is not None:
                subagent_index += 1
                subagent_id = _safe_field(subagent, "id") or _safe_field(subagent, "tool_call_id")
                if event_sink is not None and subagent_id:
                    event_sink("subagent_status", {
                        "id": str(subagent_id),
                        "name": str(_safe_field(subagent, "name", "subagent")),
                        "status": str(_safe_field(subagent, "status", "running")),
                    })

    except BaseException:
        assistant.finish(complete=False)
        raise
    if assistant.error is not None:
        raise assistant.error
    assistant.finish(complete=True)
    return tool_call_index if saw_write_todos else 0, subagent_index


def run_agent_with_event_stream(
    *,
    agent: Any,
    thread_id: str,
    run_id: str,
    content: str,
    task_kind: str | None = None,
    event_sink: StreamEventSink | None = None,
    history: list | None = None,
    checkpoint_key: str | None = None,
) -> dict[str, Any]:
    """使用官方 v3 event streaming 驱动 DeepAgent。

    DeepAgent 按 `stream_events(version="v3")` 运行。正文和任务清单通过
    `event_sink` 推给本轮调用方。运行事件落库要等运行管理按 `run_id` 写入。
    """

    stream = agent.stream_events(
        {"messages": [*(history or []), {"role": "user", "content": content}]},
        version="v3",
        config={"configurable": {"thread_id": checkpoint_key or thread_id}},
    )
    try:
        tool_call_index, subagent_index = _consume_raw_event_stream(
            stream=stream,
            thread_id=thread_id,
            run_id=run_id,
            task_kind=task_kind,
            event_sink=event_sink,
        )
        check_cancelled()
        output = stream.output
    finally:
        close = getattr(stream, "abort", None) or getattr(stream, "close", None)
        if close is not None:
            close()
    logger.info(
        "官方事件流消费完成：thread_id=%s tool_calls=%s subagents=%s",
        thread_id,
        tool_call_index,
        subagent_index,
    )
    return {"messages": _messages_from_output(output), "raw_output": output}
