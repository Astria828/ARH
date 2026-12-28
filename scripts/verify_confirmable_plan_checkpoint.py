"""Verify that continuation reads confirmed context without reviving tool calls."""

import sys
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.core.checkpoint_history import confirmed_run_context


def main() -> None:
    messages = [
        SystemMessage(content="内部规则"),
        HumanMessage(content="用户可见输入：\n给出改动方案\n\n内部执行上下文：仅用于运行"),
        AIMessage(content="", tool_calls=[
            {"name": "read_file", "args": {"path": "/project/example.txt"}, "id": "confirmed"},
            {"name": "read_file", "args": {"path": "/project/pending.txt"}, "id": "pending"},
        ]),
        ToolMessage(content="已确认的项目内容", tool_call_id="confirmed"),
        ToolMessage(content="没有匹配调用的结果", tool_call_id="unmatched"),
        AIMessage(content="好"),
        AIMessage(content="好"),
    ]
    with patch("agent.core.checkpoint_history._delta_messages_from_checkpoint", return_value=messages):
        assert confirmed_run_context("previous-run") == [
            {"role": "user", "content": "给出改动方案"},
            {"role": "assistant", "content": "上轮工具结果：已确认的项目内容"},
            {"role": "assistant", "content": "好"},
            {"role": "assistant", "content": "好"},
        ]
    print("confirmed checkpoint context verification passed")


if __name__ == "__main__":
    main()
