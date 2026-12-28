"""WP-E regression checks with a temporary project, HTTP client and simulated Agent."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
ROOT = Path(tempfile.mkdtemp(prefix="arh-wp-e-"))
os.environ["ARH_DATA_DIR"] = str(ROOT / "data")
os.environ["ARH_LOG_DIR"] = str(ROOT / "logs")
os.environ["ARH_DISABLE_SINGLE_INSTANCE"] = "1"

from fastapi.testclient import TestClient

from agent.app import app
from agent.api.run_routes import _events
from agent.core.graph import get_store
from agent.core.run_manager import RunManager
from agent.core.model_profiles import accept_run_with_model
from agent.store.config_access import UNSET


def eventually(predicate):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for run state")


def parse_sse(response):
    assert response.status_code == 200, response.text
    events = []
    for block in response.text.split("\n\n"):
        if not block.startswith("event:"):
            continue
        label, data = block.split("\n")
        event = json.loads(data.removeprefix("data: "))
        kind = label.removeprefix("event: ")
        assert kind == event.get("kind", "stream_end")
        events.append(event)
    return events


def main():
    gates = {}
    started = []
    roots = {}

    def execute(*, run, previous_run_id, model_context, cancellation, event_sink, content):
        prompt = run["prompt"]
        started.append(prompt)
        for _ in range(200):
            if prompt not in gates or gates[prompt].wait(0.01):
                break
            cancellation.check()
        cancellation.check()
        if prompt in {"失败示例", "改文件后失败"}:
            event_sink("text_delta", {"message_id": "partial", "content": "半", "complete": False})
            raise RuntimeError("provider error")
        if prompt == "确认实施这个方案":
            assert "先编写测试" in content
        if run["parent_run_id"]:
            assert previous_run_id == run["parent_run_id"]
            assert "核查" in content
        if run["permission_mode"] == "write":
            path = roots[run["project_id"]] / "change.txt"
            path.write_text("updated\n", encoding="utf-8")
        if run["task_kind"] == "planning":
            return "先编写测试。是否确认实施该方案？"
        event_sink("tool_start", {"id": "test", "name": "read_file", "status": "running", "input": "x"})
        event_sink("tool_end", {"id": "test", "name": "read_file", "status": "completed", "output": "ok"})
        if "记忆证据" in prompt:
            event_sink("tool_end", {
                "id": "memory-file", "name": "read_file", "status": "completed",
                "file_path": "/project/README.md", "output": "MEMORY_FILE_BODY",
            })
            event_sink("tool_end", {
                "id": "memory-failed", "name": "execute", "status": "failed",
                "command": "npm run start", "cwd": "/project", "exit_code": 1,
            })
            event_sink("tool_end", {
                "id": "memory-test", "name": "execute", "status": "completed",
                "command": "python -m pytest -q", "cwd": "/project", "exit_code": 0,
            })
        for index in (1, 2):
            event_sink("text_delta", {
                "message_id": f"answer-{index}", "assistant_index": index, "content": "好", "complete": True,
            })
        return "好"

    with patch("agent.core.run_manager.classify_task_kind", side_effect=lambda text: (
        "coding" if text.startswith("改") else "planning" if text == "先给方案" else "qa"
    )), TestClient(app, base_url="http://127.0.0.1:2024") as client:
        app.state.run_manager.shutdown()
        store = get_store()
        manager = app.state.run_manager = RunManager(store, execute=execute)
        headers = {"Authorization": f"Bearer {app.state.session_token}"}
        prefix = "/dashboard/api"
        profile = store.create_model_profile(name="Mock", provider="openai", model="mock")
        profile_id = profile["profile_id"]
        caps = dict.fromkeys(("text", "streaming", "tools"), True)
        store.write_model_profile_test_result(
            profile_id, expected_updated_at=profile["updated_at"], test_status="passed",
            test_detail={name: {"ok": True} for name in caps}, capabilities=caps,
        )
        store.set_default_model_profile_id(profile_id)

        def call(method, path, data=None):
            return client.request(method, prefix + path, headers=headers, json=data)

        def register(name):
            path = ROOT / name
            path.mkdir()
            (path / "change.txt").write_text("before\n", encoding="utf-8")
            response = call("POST", "/projects", {"action": "register", "path": str(path)})
            assert response.status_code == 201, response.text
            project_id = response.json()["project_id"]
            roots[project_id] = path
            return project_id

        project = register("project-a")
        second_project = register("project-b")

        def submit(prompt, request_id, *, target=project, thread=None, parent=None):
            return manager.submit(project_id=target, thread_id=thread, content=prompt, model_profile_id=UNSET,
                                  client_request_id=request_id, from_run_id=parent)["run"]

        def state(run, status):
            return store.get_run(run["run_id"])["status"] == status

        memory_route = f"/projects/{project}/memory"
        assert client.get(prefix + memory_route).status_code == 401
        assert call("GET", "/projects/nonexistent/memory").status_code == 404
        initial = call("GET", memory_route).json()
        assert initial["enabled"] and not initial["content"]
        for value in (r"本机路径D:\Private\notes", "API_KEY=example-value", "用户：你好\n助手：你好"):
            invalid = call("PATCH", memory_route, {"revision": initial["revision"], "content": value})
            assert invalid.status_code == 400, invalid.text
        seeded = call("PATCH", memory_route, {"revision": initial["revision"], "content": "旧版内容"}).json()
        assert seeded["content"] == "旧版内容"
        (roots[project] / "README.md").write_text("# 项目", encoding="utf-8")
        for action in ({"content": "手动编辑"}, {"content": ""}, {"enabled": False}):
            prompt = f"改记忆证据 {seeded['revision']}"
            gates[prompt] = Event()
            active_memory_run = submit(prompt, f"memory-{seeded['revision']}")
            eventually(lambda: prompt in started)
            changed = call("PATCH", memory_route, {"revision": seeded["revision"], **action})
            gates[prompt].set()
            assert changed.status_code == 200, changed.text
            assert call("PATCH", memory_route, {"revision": seeded["revision"], "content": "已过期"}).status_code == 409
            seeded = changed.json()
            eventually(lambda: state(active_memory_run, "completed"))
            assert call("GET", memory_route).json() == seeded
        disabled_run = submit("改记忆证据关闭", "memory-disabled")
        eventually(lambda: state(disabled_run, "completed"))
        assert call("GET", memory_route).json() == seeded
        assert call("GET", f"/projects/{second_project}/memory").json() == initial
        reopened = call("PATCH", memory_route, {"revision": seeded["revision"], "enabled": True}).json()
        assert reopened["enabled"] and not reopened["content"]
        verified = submit("改记忆证据收集", "memory-verified")
        eventually(lambda: state(verified, "completed"))
        final_memory = call("GET", memory_route).json()["content"]
        assert "python -m pytest -q" in final_memory and "README.md" in final_memory, final_memory
        assert all(value not in final_memory for value in ("已过期", "npm run start", "旧版内容", "MEMORY_FILE_BODY"))
        (roots[project] / "change.txt").write_text("before\n", encoding="utf-8")

        for prompt in ("读一", "读二", "改文件"):
            gates[prompt] = Event()
        first = submit("读一", "one")
        second = submit("读二", "two")
        eventually(lambda: "读一" in started and "读二" in started)
        assert client.get(prefix + "/runs/by-request/one").status_code == 401
        found = call("GET", "/runs/by-request/one").json()
        assert found["run_id"] == first["run_id"] and found["thread_id"] == first["thread_id"]
        assert call("GET", "/runs/by-request/missing").status_code == 404
        writer = submit("改文件", "write")
        later = submit("读三", "later")
        cancelled = submit("改然后取消", "cancel")
        parallel = submit("另一个项目", "parallel", target=second_project)
        assert state(writer, "queued") and state(later, "queued")
        eventually(lambda: state(parallel, "completed"))
        assert submit("读一", "one")["run_id"] == first["run_id"]
        busy = call("POST", f"/threads/{first['thread_id']}/stream-message", {
            "content": "另一标签页发送", "client_request_id": "another-tab",
        })
        assert busy.status_code == 409 and busy.json()["error"]["code"] == "thread_busy"
        assert call("DELETE", f"/threads/{first['thread_id']}").status_code == 409
        assert call("POST", f"/runs/{cancelled['run_id']}/cancel").json()["status"] == "cancelled"
        assert "改然后取消" not in started
        cursor = call("GET", f"/runs/{first['run_id']}/events").json()["cursor"]
        async def disconnect():
            stream = _events(first["run_id"], 0)
            assert "run_accepted" in await anext(stream)
            await stream.aclose()

        client.portal.call(disconnect)
        assert state(first, "running")
        gates["读一"].set()
        eventually(lambda: state(first, "completed"))
        assert state(writer, "queued")
        gates["读二"].set()
        eventually(lambda: "改文件" in started)
        assert state(later, "queued")
        gates["改文件"].set()
        eventually(lambda: state(later, "completed"))
        live = parse_sse(call("GET", f"/runs/{first['run_id']}/live?after_seq={cursor}"))
        assert [event["content"] for event in live if event.get("kind") == "text_delta"] == ["好", "好"]
        assert live[-2]["kind"] == "run_terminal" and "seq" not in live[-1]
        tool = next(event for event in live if event.get("kind") == "tool_end")
        assert (tool["input"], tool["output"]) == ("x", "ok")
        diff = call("GET", f"/runs/{writer['run_id']}/diff").json()
        assert diff["status"] == "ready" and "+updated" in diff["files"][0]["diff_text"], diff
        with patch("agent.api.run_routes.diff_file", side_effect=OSError("simulated missing snapshot")):
            unreadable = call("GET", f"/runs/{writer['run_id']}/diff").json()
            assert unreadable["status"] == "failed" and unreadable["coverage_note"]
        assert call("GET", f"/runs/{first['run_id']}/events?after_seq=9999").status_code == 400

        reply = parse_sse(call("POST", "/threads/stream-message", {
            "content": "先给方案", "project_id": project, "client_request_id": "plan",
        }))
        assert reply[0]["kind"] == "run_accepted"
        thread_id = reply[0]["thread_id"]
        detail = call("GET", f"/threads/{thread_id}").json()
        assert detail["latest_plan"]["plan_text"].startswith("先编写测试")
        assert detail["latest_plan"]["can_implement"] is True
        ambiguous = call("POST", f"/threads/{thread_id}/stream-message", {
            "content": "开始实施，但把范围改为另一模块", "client_request_id": "ambiguous",
        })
        assert ambiguous.status_code == 409 and ambiguous.json()["error"]["code"] == "plan_scope_unclear"
        earlier = call("POST", f"/threads/{thread_id}/stream-message", {
            "content": "开始实施上一版方案", "client_request_id": "earlier-plan",
        })
        assert earlier.status_code == 409 and earlier.json()["error"]["code"] == "plan_scope_unclear"
        applied = parse_sse(call("POST", f"/threads/{thread_id}/stream-message", {
            "content": "确认实施这个方案", "client_request_id": "approve", "project_id": second_project,
        }))
        assert applied[0]["permission_mode"] == "write" and applied[0]["project_id"] == project
        detail = call("GET", f"/threads/{thread_id}").json()
        assert detail["latest_plan"]["can_implement"] is False
        stale = call("POST", f"/threads/{thread_id}/stream-message", {
            "content": "开始实施", "client_request_id": "repeat-approval",
        })
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "plan_not_confirmable"

        write_failed = submit("改文件后失败", "write-failed")
        eventually(lambda: state(write_failed, "failed"))
        cautious_resume = parse_sse(call("POST", f"/threads/{write_failed['thread_id']}/continue", {
            "from_run_id": write_failed["run_id"], "content": "继续，只读核查，不要修改代码",
            "client_request_id": "read-only-resume",
        }))
        assert cautious_resume[0]["permission_mode"] == "read"
        second_failure = submit("改文件后失败", "another-write-failed")
        eventually(lambda: state(second_failure, "failed"))
        default_resume = parse_sse(call("POST", f"/threads/{second_failure['thread_id']}/continue", {
            "from_run_id": second_failure["run_id"], "content": "继续上一次任务，先检查已执行的步骤。",
            "client_request_id": "default-resume",
        }))
        assert default_resume[0]["permission_mode"] == "write"

        failed = submit("失败示例", "failure")
        eventually(lambda: state(failed, "failed"))
        detail = call("GET", f"/threads/{failed['thread_id']}").json()
        assert detail["messages"][-1]["content"] == "半" and not detail["messages"][-1]["complete"]
        next_run = submit("继续任务", "continue", thread=failed["thread_id"])
        eventually(lambda: state(next_run, "completed"))
        assert next_run["parent_run_id"] == failed["run_id"]
        assert submit("继续任务", "continue", thread=failed["thread_id"])["run_id"] == next_run["run_id"]
        old = call("POST", f"/threads/{failed['thread_id']}/continue", {
            "from_run_id": failed["run_id"], "content": "继续", "client_request_id": "too-late",
        })
        assert old.status_code == 409 and old.json()["error"]["code"] == "continue_not_latest"
        old_run = failed["run_id"]
        assert call("DELETE", f"/threads/{failed['thread_id']}").status_code == 204
        assert call("GET", f"/runs/{old_run}").status_code == 404

        read_failed = submit("失败示例", "read-failed-before-write")
        eventually(lambda: state(read_failed, "failed"))
        read_then_write = parse_sse(call("POST", f"/threads/{read_failed['thread_id']}/continue", {
            "from_run_id": read_failed["run_id"], "content": "继续，创建一个文件",
            "client_request_id": "write-after-failed-read",
        }))
        assert read_failed["permission_mode"] == "read" and state(read_failed, "failed")
        assert read_then_write[0]["permission_mode"] == "write" and read_then_write[-2]["status"] == "completed"

        gates["取消执行"] = Event()
        stopping = submit("取消执行", "stop")
        eventually(lambda: "取消执行" in started)
        assert call("POST", f"/runs/{stopping['run_id']}/cancel").json()["status"] == "cancelling"
        eventually(lambda: state(stopping, "cancelled"))
        assert call("POST", f"/runs/{stopping['run_id']}/cancel").json()["status"] == "cancelled"
        assert (roots[project] / "change.txt").exists()

        orphan, _ = accept_run_with_model(
            store, project_id=project, task_kind="qa", prompt="重启前的任务", client_request_id="orphan",
        )
        orphan_run = orphan["run"]
        store.interrupt_leftover_runs()
        assert state(orphan_run, "interrupted")
        recovered = submit("继续", "recover", thread=orphan_run["thread_id"], parent=orphan_run["run_id"])
        eventually(lambda: state(recovered, "completed"))
        assert state(orphan_run, "interrupted") and recovered["run_id"] != orphan_run["run_id"]

    print("WP-E workflow verification passed")


if __name__ == "__main__":
    main()
