from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.streaming_runtime import run_agent_with_event_stream


class FakeStream:
    """模拟官方 `stream_events(version="v3")` 返回的同步流对象。"""

    def __iter__(self):
        yield {
            "method": "messages",
            "params": {
                "namespace": (),
                "data": [
                    {
                        "event": "content-block-delta",
                        "delta": {"type": "text-delta", "text": "正在"},
                    }
                ],
            },
        }
        yield {
            "method": "messages",
            "params": {
                "namespace": (),
                "data": [
                    {
                        "event": "content-block-delta",
                        "delta": {"type": "text-delta", "text": "分析任务"},
                    }
                ],
            },
        }
        yield {
            "method": "tool_calls",
            "params": {
                "data": {
                    "id": "todos-1",
                    "tool_name": "write_todos",
                    "input": {
                        "todos": [
                            {"content": "读取仓库上下文", "status": "completed"},
                            {"content": "归纳目录结构", "status": "in_progress"},
                        ]
                    },
                    "completed": True,
                    "error": None,
                }
            },
        }
        yield {
            "method": "subagents",
            "params": {"data": {"name": "reviewer", "status": "completed", "path": ["reviewer"]}},
        }

    @property
    def output(self) -> dict[str, list]:
        return {"messages": []}


class FakeAgent:
    """提供和 DeepAgent 一样的 stream_events 方法，避免验证时消耗模型。"""

    def stream_events(self, *args, **kwargs) -> FakeStream:
        return FakeStream()


def main() -> None:
    thread_id = f"stream-test-{uuid4()}"
    run_id = f"run-{uuid4()}"
    seen: list[tuple[str, dict]] = []
    run_agent_with_event_stream(
        agent=FakeAgent(),
        thread_id=thread_id,
        run_id=run_id,
        content="test",
        event_sink=lambda kind, payload: seen.append((kind, payload)),
    )
    kinds = [kind for kind, _payload in seen]
    if "message_start" not in kinds or "text_delta" not in kinds:
        raise AssertionError(f"正文没有推给 event_sink，实际：{kinds}")
    if "todo_delta" not in kinds:
        raise AssertionError(f"任务清单没有推给 event_sink，实际：{kinds}")
    text = "".join(payload.get("content", "") for kind, payload in seen if kind == "text_delta")
    if "正在分析任务" not in text:
        raise AssertionError(f"累计正文不正确，实际：{text}")
    print("streaming runtime verification passed")


if __name__ == "__main__":
    main()
