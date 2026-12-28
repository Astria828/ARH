"""Enforce cancellation before model and tool calls and report tool lifecycle."""

import json
import re

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage

from agent.core.cancellation import check_cancelled
from agent.core.project_environment import command_observer


class RunControlMiddleware(AgentMiddleware):
    def __init__(self, sink=None, *, can_execute=True):
        super().__init__()
        self.sink = sink
        self.can_execute = can_execute

    def before_model(self, state, runtime):
        check_cancelled()

    def wrap_tool_call(self, request, handler):
        check_cancelled()
        call = request.tool_call
        name = call["name"]
        call_id = call["id"]
        details = {"id": call_id, "name": name, "title": name}
        subagent = call["args"].get("subagent_type") if name == "task" else None
        if name == "execute":
            details["command"] = str(call["args"].get("command", ""))[:2000]
            details["cwd"] = "/project"
        elif name in {"read_file", "write_file", "edit_file"} and isinstance(call["args"].get("file_path"), str):
            details["file_path"] = call["args"]["file_path"][:1024]
        if self.sink is not None:
            self.sink("tool_start", {
                **details, "status": "running", "input": str(call["args"])[:2000],
            })
            if subagent:
                self.sink("subagent_status", {"id": call_id, "name": subagent, "status": "running"})
        if name == "execute":
            if not self.can_execute:
                result = ToolMessage(content="子 Agent 无权执行命令。", tool_call_id=call_id, status="error")
            else:
                def report_environment(fields):
                    details.update(fields)
                    if self.sink is not None:
                        self.sink("tool_progress", {**details, "status": "running"})

                token = command_observer.set(report_environment)
                try:
                    result = handler(request)
                finally:
                    command_observer.reset(token)
        else:
            result = handler(request)
        if self.sink is not None:
            output = getattr(result, "content", "")
            data = getattr(result, "artifact", None)
            if not isinstance(data, dict):
                try:
                    data = json.loads(output) if isinstance(output, str) else {}
                except ValueError:
                    data = {}
            data = data if isinstance(data, dict) else {}
            exit_code = data.get("exit_code")
            if name == "execute" and exit_code is None and isinstance(output, str):
                match = re.search(
                    r"\[Command (?:succeeded|failed) with exit code (-?\d+)\]"
                    r"(?:\s*\[Output was truncated due to size limits\])?\s*$", output,
                )
                if match:
                    exit_code = int(match.group(1))
            failed = (
                getattr(result, "status", None) == "error"
                or data.get("ok") is False or data.get("status") == "error"
                or exit_code not in (None, 0)
            )
            self.sink("tool_end", {
                **details, "status": "failed" if failed else "completed",
                "output": str(output)[:16000], "exit_code": exit_code,
                "truncated": bool(data.get("truncated")) or (
                    isinstance(output, str) and output.endswith("[Output was truncated due to size limits]")
                ) or len(str(output)) > 16000,
                "result_unknown": data.get("result_unknown") is True,
            })
            if name == "propose_file_write" and not failed and data.get("ok") is True:
                self.sink("file_write_proposal", {
                    "id": call_id, "action": data["action"], "file_path": data["file_path"],
                    "requirements": data["requirements"],
                })
            if subagent:
                self.sink("subagent_status", {
                    "id": call_id, "name": subagent, "status": "failed" if failed else "completed",
                })
        return result
