"""Run the assembled DeepAgents graph against a mock Chat Completions service."""

import json
from pathlib import Path
from unittest.mock import patch

from verify_run_workflow import ROOT, TestClient, app, get_store, parse_sse

import httpx

from agent.core.graph import get_checkpointer
from agent.core.project_rules import MAX_RULE_BYTES

RECORD_PATH = "/project/week5_course_record.txt"
RECORD_TEXT = "week5课程记录"
STRUCTURED_PATH = "/project/week5_structured.txt"
STRUCTURED_REQUIREMENTS = "只写入‘结构化记录’，UTF-8 无 BOM。"
FRONTEND_FILE = "/project/前端 项目/src/sample.txt"
BACKEND_FILE = "/project/后端/new.txt"
RULE_ROOT = "ARH_ROOT_RULE"
RULE_FRONTEND = "ARH_FRONTEND_RULE"
RULE_SRC = "ARH_SRC_RULE"
RULE_BACKEND = "ARH_BACKEND_RULE"
RULE_BACKEND_UPDATED = "ARH_UPDATED_BACKEND_RULE"
MEMORY_MARK = "ARH_PROJECT_MEMORY_CONTENT"
RECORD_PREVIEW = (
    "还不行。本轮仍是只读任务。切换后我会执行：\n\n"
    f"- 新建 `{RECORD_PATH}`\n- 内容仅一行：`{RECORD_TEXT}`\n"
    "- UTF-8 无 BOM，末尾不加多余空行\n- 不涉及 Git"
)


def _chat_response(delta, finish):
    packet = {"id": "mock", "object": "chat.completion.chunk", "created": 0, "model": "mock",
              "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                          text=f"data: {json.dumps(packet)}\n\ndata: [DONE]\n\n")


def _tool_response(name, call_id, **args):
    return _chat_response({"role": "assistant", "tool_calls": [{
        "index": 0, "id": call_id, "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }]}, "tool_calls")


def _system_text(data):
    parts = []
    for message in data["messages"]:
        if message["role"] != "system":
            continue
        content = message["content"]
        parts.append(content if isinstance(content, str) else " ".join(
            block.get("text", "") for block in content if isinstance(block, dict)
        ))
    return "\n".join(parts)


def rules_reply(data, user, last):
    system = _system_text(data)
    assert RULE_ROOT in system, system
    call = last.get("tool_call_id")
    if "验证规则继续" in user:
        expected = RULE_BACKEND_UPDATED if "上轮目标" in user else RULE_BACKEND
        assert expected in system and RULE_FRONTEND not in system, system
        if expected == RULE_BACKEND:
            return httpx.Response(400, json={"error": {"message": "模拟首轮失败"}})
    elif "验证规则规划" in user:
        assert system.index(RULE_ROOT) < system.index(RULE_FRONTEND) < system.index(RULE_SRC), system
        assert RULE_BACKEND not in system, system
    elif "验证规则审查" in user:
        if call is None:
            assert RULE_FRONTEND not in system and RULE_BACKEND not in system, system
            return _tool_response("get_review_diff_summary", "rules_diff")
        if call == "rules_diff":
            assert RULE_FRONTEND in system and RULE_SRC in system and RULE_BACKEND in system, system
            return _tool_response("write_file", "rules_read_only", file_path="/project/后端/forbidden.txt", content="forbidden")
    elif call is None:
        assert RULE_FRONTEND not in system and RULE_BACKEND not in system, system
        return _tool_response("read_file", "rules_frontend_read", file_path=FRONTEND_FILE)
    elif call == "rules_frontend_read":
        assert RULE_SRC in system and RULE_BACKEND not in system, system
        return _tool_response("edit_file", "rules_frontend_edit", file_path=FRONTEND_FILE, old_string="start", new_string="frontend")
    elif call == "rules_frontend_edit":
        assert RULE_BACKEND not in system, system
        return _tool_response("write_file", "rules_backend_first", file_path=BACKEND_FILE, content="backend")
    elif call == "rules_backend_first":
        assert "写入尚未执行" in last["content"], last
        assert not (ROOT / "rules-project" / "后端" / Path(BACKEND_FILE).name).exists()
        assert RULE_BACKEND in system and RULE_SRC in system, system
        return _tool_response("write_file", "rules_backend_retry", file_path=BACKEND_FILE, content="backend")
    elif call == "rules_backend_retry":
        assert "new.txt" in last["content"], last
    return _chat_response({"role": "assistant", "content": "好"}, "stop")


def reply(request):
    data = json.loads(request.content)
    assert request.url.path == "/v1/chat/completions"
    assert data["stream"] and data["tools"]
    user = next(message["content"] for message in reversed(data["messages"]) if message["role"] == "user")
    last = data["messages"][-1]
    if "核对长期记忆" in user:
        enabled = "开启" in user
        assert (MEMORY_MARK in _system_text(data)) is enabled, data["messages"]
        if not enabled:
            assert MEMORY_MARK not in json.dumps(data["messages"])
        if last["role"] != "tool":
            return _tool_response("read_file", "memory_read", file_path="/memories/project.md")
        assert (MEMORY_MARK in last["content"]) is enabled, last
        return _chat_response({"role": "assistant", "content": "好"}, "stop")
    if "验证规则" in user:
        return rules_reply(data, user, last)
    reviewing = "审查本轮" in user
    read_then_edit = "先读取 sample.txt，再改写 sample.txt" in user
    creating = "保存为 summary.md" in user
    preview_record = "只读检查 week5" in user
    approved_record = f"用户确认新建 `{RECORD_PATH}`" in user
    preview_structured = "只读检查结构化文件操作" in user
    approved_structured = f"用户确认新建 `{STRUCTURED_PATH}`" in user
    available = {tool["function"]["name"] for tool in data["tools"]}
    if reviewing and last.get("tool_call_id") != "call_finding":
        if last.get("tool_call_id") == "call_review_diff":
            evidence = json.loads(last["content"])
            assert evidence["ok"] and evidence["files"][0]["path"] == "sample.txt", evidence
            name, call_id = "add_review_finding", "call_finding"
            args = {"file": "sample.txt", "line": 1, "severity": "info", "title": "合成验证", "description": "记录新行验证。"}
        else:
            name, call_id, args = "get_review_diff_summary", "call_review_diff", {}
        assert name in available
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]}
        finish = "tool_calls"
    elif read_then_edit and last["role"] != "tool":
        assert "read_file" in available
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": "call_read_before_edit", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"file_path": "/project/sample.txt"})},
        }]}
        finish = "tool_calls"
    elif last["role"] == "tool" and last.get("tool_call_id") != "call_read_before_edit":
        if reviewing:
            assert json.loads(last["content"])["status"] == "open", last
        elif approved_record or approved_structured:
            assert (STRUCTURED_PATH if approved_structured else RECORD_PATH) in last["content"], last
        elif preview_structured:
            assert "已记录待确认操作" in last["content"], last
        else:
            assert ("summary.md" if creating else "sample.txt") in last["content"]
        text = RECORD_PREVIEW if preview_record else f"确认后我就可以创建 `{STRUCTURED_PATH}`。" if preview_structured else "好"
        delta = {"role": "assistant", "content": text}
        finish = "stop"
    else:
        writes = read_then_edit or "修改项目" in user
        if read_then_edit:
            assert "demo" in last["content"], last
        if approved_record:
            assert any(RECORD_PREVIEW in message["content"] for message in data["messages"] if message["role"] == "assistant")
            name, args = "write_file", {"file_path": RECORD_PATH, "content": RECORD_TEXT}
        elif preview_structured:
            name, args = "propose_file_write", {
                "action": "新建", "file_path": STRUCTURED_PATH, "requirements": STRUCTURED_REQUIREMENTS,
            }
        elif approved_structured:
            assert STRUCTURED_REQUIREMENTS in user
            assert "propose_file_write" not in available
            name, args = "write_file", {"file_path": STRUCTURED_PATH, "content": "结构化记录"}
        elif creating:
            name, args = "write_file", {"file_path": "/project/summary.md", "content": "demo\n"}
        elif writes:
            name, args = "edit_file", {"file_path": "/project/sample.txt", "old_string": "demo", "new_string": "updated\n"}
        else:
            name, args = "ls", {"path": "/project"}
        assert name in available
        delta = {"role": "assistant", "tool_calls": [{
            "index": 0, "id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]}
        finish = "tool_calls"
    return _chat_response(delta, finish)


def verify_project_rules(client, headers):
    project = ROOT / "rules-project"
    frontend = project / "前端 项目" / "src"
    backend = project / "后端"
    frontend.mkdir(parents=True)
    backend.mkdir()
    (project / "AGENTS.md").write_text(RULE_ROOT, encoding="utf-8-sig")
    (frontend.parent / "AGENTS.md").write_text(RULE_FRONTEND, encoding="utf-8")
    (frontend / "AGENTS.md").write_text(RULE_SRC, encoding="utf-8")
    (frontend / "sample.txt").write_text("start", encoding="utf-8")
    (backend / "AGENTS.md").write_text(RULE_BACKEND + "\n该目录约定不会授予写权限。", encoding="utf-8")
    prefix = "/dashboard/api"
    registration = client.post(f"{prefix}/projects", headers=headers, json={"action": "register", "path": str(project)})
    assert registration.status_code == 201, registration.text
    project_id = registration.json()["project_id"]
    rules_route = f"{prefix}/projects/{project_id}/rules"
    sources = client.get(rules_route, headers=headers, params={"path": FRONTEND_FILE}).json()["rules"]
    assert [(row["scope"], row["status"]) for row in sources] == [
        ("/project", "loaded"), ("/project/前端 项目", "loaded"), ("/project/前端 项目/src", "loaded"),
    ], sources
    assert all(row.keys() == {"path", "scope", "status"} for row in sources)
    assert client.get(rules_route, headers=headers, params={"path": "../outside"}).status_code == 422
    invalid = frontend / "AGENTS.md"
    invalid.write_bytes(b"\xff")
    assert client.get(rules_route, headers=headers, params={"path": FRONTEND_FILE}).json()["rules"][-1]["status"] == "unreadable"
    invalid.write_bytes(b"x" * (MAX_RULE_BYTES + 1))
    assert client.get(rules_route, headers=headers, params={"path": FRONTEND_FILE}).json()["rules"][-1]["status"] == "too_large"
    invalid.write_text(RULE_SRC, encoding="utf-8")

    new_thread = f"{prefix}/threads/stream-message"

    def submit(path, request_id, content, **params):
        return parse_sse(client.post(path, headers=headers, json={
            "content": content, "client_request_id": request_id, **params,
        }))

    planned = submit(new_thread, "rules-planning", f"先给我一个实施方案，验证规则规划 `{FRONTEND_FILE}`", project_id=project_id)
    assert planned[0]["task_kind"] == "planning" and planned[-2]["status"] == "completed", planned
    written = submit(new_thread, "rules-write", "请修改项目，验证规则按目录加载", project_id=project_id)
    assert written[0]["permission_mode"] == "write" and written[-2]["status"] == "completed", written
    assert any(event.get("status") == "failed" and "写入尚未执行" in event.get("output", "") for event in written)
    assert (backend / Path(BACKEND_FILE).name).read_text(encoding="utf-8") == "backend"
    assert (frontend / "sample.txt").read_text(encoding="utf-8") == "frontend"
    thread = f"{prefix}/threads/{written[0]['thread_id']}"
    reviewed = submit(f"{thread}/stream-message", "rules-review", "审查本轮变更，保持只读，验证规则审查")
    assert reviewed[0]["task_kind"] == "review" and reviewed[-2]["status"] == "completed", reviewed
    assert not (backend / "forbidden.txt").exists()

    failed = submit(new_thread, "rules-before-update", f"修改 `{BACKEND_FILE}` 并验证规则继续", project_id=project_id)
    assert failed[-2]["status"] == "failed", failed
    (backend / "AGENTS.md").write_text(RULE_BACKEND_UPDATED, encoding="utf-8")
    resumed = submit(f"{prefix}/threads/{failed[0]['thread_id']}/continue", "rules-after-update", "继续",
                     from_run_id=failed[0]["run_id"])
    assert resumed[-2]["status"] == "completed" and resumed[0]["run_id"] != failed[0]["run_id"], resumed


def main():
    with (
        patch("agent.core.model.DefaultHttpxClient", side_effect=lambda **kwargs: httpx.Client(
            transport=httpx.MockTransport(reply), **kwargs,
        )),
        patch("agent.core.model.DefaultAsyncHttpxClient", side_effect=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(reply), **kwargs,
        )),
        TestClient(app, base_url="http://127.0.0.1:2024") as client,
    ):
        store = get_store()
        profile = store.create_model_profile(name="Mock", provider="custom", base_url="https://mock.invalid/v1", model="mock")
        profile_id = profile["profile_id"]
        caps = dict.fromkeys(("text", "streaming", "tools"), True)
        store.write_model_profile_test_result(
            profile_id, expected_updated_at=profile["updated_at"], test_status="passed",
            test_detail={name: {"ok": True} for name in caps}, capabilities=caps,
        )
        store.set_default_model_profile_id(profile_id)
        headers = {"Authorization": f"Bearer {app.state.session_token}"}
        project = ROOT / "tool-project"
        project.mkdir()
        (project / "sample.txt").write_text("demo", encoding="utf-8")
        registration = client.post("/dashboard/api/projects", headers=headers,
                                   json={"action": "register", "path": str(project)})
        assert registration.status_code == 201, registration.text
        response = client.post("/dashboard/api/threads/stream-message", headers=headers, json={
            "project_id": registration.json()["project_id"],
            "content": "怎么修改 sample.txt？", "client_request_id": "agent-test",
        })
        events = parse_sse(response)
        assert events[0]["kind"] == "run_accepted" and events[-2]["status"] == "completed", events
        assert events[0]["permission_mode"] == "read"
        assert any(event.get("name") == "ls" and event.get("kind") == "tool_end" for event in events), events
        assert any(event.get("content") == "好" and event.get("complete") for event in events), events
        run_id, thread_id = events[0]["run_id"], events[0]["thread_id"]
        checkpointer = get_checkpointer()
        assert checkpointer.get_tuple({"configurable": {"thread_id": run_id}}) is not None
        assert checkpointer.get_tuple({"configurable": {"thread_id": thread_id}}) is None
        thread_route = f"/dashboard/api/threads/{thread_id}/stream-message"
        write_request = {"content": "继续，先读取 sample.txt，再改写 sample.txt", "client_request_id": "agent-write-test"}
        written = parse_sse(client.post(thread_route, headers=headers, json=write_request))
        assert written[0]["permission_mode"] == "write"
        assert written[0]["thread_id"] == thread_id and written[0]["run_id"] != run_id
        assert written[-2]["status"] == "completed", written
        completed_tools = [
            event["name"] for event in written
            if event.get("kind") == "tool_end" and event.get("status") == "completed"
        ]
        assert completed_tools == ["read_file", "edit_file"], written
        retried = parse_sse(client.post(thread_route, headers=headers, json=write_request))
        assert retried[0]["run_id"] == written[0]["run_id"]
        assert (project / "sample.txt").read_text(encoding="utf-8") == "updated\n"
        diff = client.get(f"/dashboard/api/runs/{written[0]['run_id']}/diff", headers=headers).json()
        assert diff["status"] == "ready" and "+updated" in diff["files"][0]["diff_text"]
        written_thread = written[0]["thread_id"]
        reviewed = parse_sse(client.post(f"/dashboard/api/threads/{written_thread}/stream-message", headers=headers, json={
            "content": "审查本轮变更，不要修改代码", "client_request_id": "agent-review-test",
        }))
        assert reviewed[0]["permission_mode"] == "read" and reviewed[-2]["status"] == "completed", reviewed
        findings = store.list_review_findings(written_thread)
        assert len(findings) == 1 and findings[0]["run_id"] == reviewed[0]["run_id"]
        assert written[0]["run_id"] in findings[0]["description"]
        assert (project / "sample.txt").read_text(encoding="utf-8") == "updated\n"
        created = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "把刚才读到的内容保存为 summary.md", "client_request_id": "agent-create-test",
        }))
        assert created[0]["permission_mode"] == "write" and created[-2]["status"] == "completed", created
        assert (project / "summary.md").read_text(encoding="utf-8") == "demo\n"

        unscoped = client.post(thread_route, headers=headers, json={
            "content": "确认创建", "client_request_id": "unscoped-confirmation",
        })
        assert unscoped.status_code == 409 and unscoped.json()["error"]["code"] == "file_write_not_confirmable"
        preview = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "只读检查 week5 记录文件并说明下一步", "client_request_id": "preview-record",
        }))
        preview_id = preview[0]["run_id"]
        assert preview[0]["permission_mode"] == "read" and preview[-2]["status"] == "completed", preview
        record_path = project / "week5_course_record.txt"
        assert not record_path.exists()
        mismatched = client.post(thread_route, headers=headers, json={
            "content": "确认改写", "client_request_id": "mismatched-confirmation",
        })
        assert mismatched.status_code == 409 and mismatched.json()["error"]["code"] == "file_write_not_confirmable"
        confirm_request = {"content": "确认创建", "client_request_id": "confirm-record"}
        confirmed = parse_sse(client.post(thread_route, headers=headers, json=confirm_request))
        confirmed_id = confirmed[0]["run_id"]
        assert confirmed[0]["thread_id"] == thread_id and confirmed_id != preview_id
        assert confirmed[0]["permission_mode"] == "write" and confirmed[-2]["status"] == "completed", confirmed
        assert store.get_run(preview_id)["permission_mode"] == "read"
        assert record_path.read_bytes() == RECORD_TEXT.encode("utf-8")
        confirmed_diff = client.get(f"/dashboard/api/runs/{confirmed_id}/diff", headers=headers).json()
        assert confirmed_diff["status"] == "ready" and confirmed_diff["files"][0]["path"] == record_path.name
        retried = parse_sse(client.post(thread_route, headers=headers, json=confirm_request))
        assert retried[0]["run_id"] == confirmed_id

        preview = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "只读检查结构化文件操作", "client_request_id": "preview-structured-record",
        }))
        assert preview[0]["permission_mode"] == "read" and preview[-2]["status"] == "completed", preview
        proposal = next(event for event in preview if event.get("kind") == "file_write_proposal")
        assert proposal["file_path"] == STRUCTURED_PATH and proposal["requirements"] == STRUCTURED_REQUIREMENTS
        target = project / "week5_structured.txt"
        assert not target.exists()
        confirmed = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "确认创建", "client_request_id": "confirm-structured-record",
        }))
        assert confirmed[0]["permission_mode"] == "write" and confirmed[-2]["status"] == "completed", confirmed
        assert target.read_bytes() == "结构化记录".encode("utf-8")
        memory_path = f"/dashboard/api/projects/{registration.json()['project_id']}/memory"
        seeded = client.patch(memory_path, headers=headers, json={"revision": 0, "content": MEMORY_MARK})
        assert seeded.status_code == 200, seeded.text
        memory_run = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "核对长期记忆开启", "client_request_id": "memory-on",
        }))
        assert memory_run[-2]["status"] == "completed", memory_run
        disabled = client.patch(memory_path, headers=headers, json={"revision": seeded.json()["revision"], "enabled": False})
        assert disabled.status_code == 200, disabled.text
        memory_run = parse_sse(client.post(thread_route, headers=headers, json={
            "content": "核对长期记忆关闭", "client_request_id": "memory-off",
        }))
        assert memory_run[-2]["status"] == "completed", memory_run
        verify_project_rules(client, headers)
    print("WP-E assembled Agent verification passed")


if __name__ == "__main__":
    main()
