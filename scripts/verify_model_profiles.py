"""Verify WP-D with a temporary database, synthetic credentials and mock HTTP."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(tempfile.mkdtemp(prefix="arh-wp-d-"))
os.environ["ARH_DATA_DIR"] = str(ROOT / "data")
os.environ["ARH_STORE_DIR"] = str(ROOT / "data" / "data")
os.environ["STORE_DB_PATH"] = str(ROOT / "data" / "data" / "store.sqlite")
os.environ["CHECKPOINT_DB_PATH"] = str(ROOT / "data" / "data" / "checkpoints.sqlite")
os.environ["LANGGRAPH_STORE_DB_PATH"] = str(ROOT / "data" / "data" / "langgraph_store.sqlite")
os.environ["ARH_LOG_DIR"] = str(ROOT / "data" / "logs")
os.environ["ARH_DISABLE_SINGLE_INSTANCE"] = "1"
os.environ["ARH_PORT"] = "2024"
os.environ["ARH_HOST"] = "127.0.0.1"

from fastapi.testclient import TestClient  # noqa: E402
from openai import DefaultAsyncHttpxClient, DefaultHttpxClient  # noqa: E402

from agent.app import app  # noqa: E402
from agent.core import credentials, model_profiles, settings  # noqa: E402
from agent.core.graph import get_store  # noqa: E402
from agent.core.model import make_main_model  # noqa: E402
from agent.core.startup_repair import repair_open_business_state  # noqa: E402
from agent.core.task_intent import classify_task_kind  # noqa: E402
from agent.server import get_agent  # noqa: E402
from agent.store import StoreConflictError  # noqa: E402
from agent.tools.github_tools import resolve_github_token  # noqa: E402

KEY = "test-key-original-1234"
REPLACEMENT = "test-key-rotation-1234"
GITHUB_TOKEN = "test-github-credential-5678"
PREFIX = "/dashboard/api"
httpx = import_module(DefaultHttpxClient.__mro__[1].__module__.split(".")[0])


class ModelService:
    """Serve only the synthetic Chat Completions test fixture."""

    def __init__(self):
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert set(body["messages"][0]) == {"role", "content"}
        self.requests.append((body, request.headers.get("authorization")))
        if body["model"] == "denied":
            return httpx.Response(401, json={"error": {"message": KEY}})
        if body["model"] == "missing":
            return httpx.Response(404, json={"error": {"code": "model_not_found", "message": KEY}})
        if body["model"] == "bad-address":
            raise httpx.ConnectError("test network failure")
        if body["model"] == "wrong-path":
            return httpx.Response(301, headers={"Location": "https://other.invalid/"})
        if body.get("stream"):
            if body.get("tools") and body["model"] == "stream-tools-rejected":
                return httpx.Response(400, json={"error": {"message": "Streaming tool calls unavailable"}})
            delta = {"role": "assistant", "content": "OK"}
            if body.get("tools") and body["model"] != "text-only":
                delta = {"role": "assistant", "tool_calls": [{
                    "index": 0, "id": "call_test", "type": "function",
                    "function": {"name": body["tools"][0]["function"]["name"], "arguments": "{}"},
                }]}
            payload = {"id": "test", "object": "chat.completion.chunk", "created": 0, "model": body["model"],
                       "choices": [{"index": 0, "delta": delta,
                                    "finish_reason": "tool_calls" if "tool_calls" in delta else "stop"}]}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  text=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n")
        message = {"role": "assistant", "content": "OK"}
        if body.get("tools") and body["model"] != "text-only":
            function = body["tools"][0]["function"]
            args = {} if function["name"] == "arh_connection_check" else {
                "task_kind": "qa", "confidence": 0.9, "reason": "解释概念",
            }
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_test", "type": "function", "function": {"name": function["name"], "arguments": json.dumps(args)}},
            ]}
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
        })


def run(client: TestClient, secret_storage: dict[str, str], service: ModelService) -> None:
    assert client.get(PREFIX + "/model-profiles").status_code == 401
    headers = {"Authorization": f"Bearer {app.state.session_token}"}

    def call(method, path, status=200, data=None):
        response = client.request(method, PREFIX + path, headers=headers, json=data)
        assert response.status_code == status, f"{method} {path}: expected {status}, got {response.status_code}"
        assert all(secret not in response.text for secret in (KEY, REPLACEMENT, GITHUB_TOKEN))
        return response.json() if response.content else None

    assert call("GET", "/model-profiles") == []
    initial_options = {"temperature": 0.1, "timeout_s": 8, "max_tokens": 64}
    first = call("POST", "/model-profiles", 201, {"name": "first", "provider": "openai", "model": "test",
                                                  "api_key": KEY, "request_options": initial_options})
    first_id = first["profile_id"]
    first_path = f"/model-profiles/{first_id}"
    target = credentials.model_target(first_id)
    assert secret_storage[target] == KEY
    assert first["base_url"] == "https://api.openai.com/v1" and first["test_status"] == "untested"
    assert first["has_api_key"] and first["api_key_hint"] == "...1234" and "api_key_ref" not in first
    assert call("PATCH", first_path, data={"api_key": "", "name": "renamed"})["has_api_key"]
    assert secret_storage[target] == KEY
    assert call("PATCH", first_path, 400, {"api_key": KEY, "clear_api_key": True})["error"]["code"] == "invalid_request"
    assert call("PATCH", first_path, 400, {"base_url": "https://user:secret@model.invalid/v1"})["error"]["code"] == "invalid_request"

    result = call("POST", first_path + "/test")
    assert result["test_status"] == "passed" and result["usable_for_agent"], result["test_detail"]
    assert all(header == f"Bearer {KEY}" for _, header in service.requests)
    assert all(len(body["messages"]) == 1 for body, _ in service.requests)

    second = call("POST", first_path + "/copy", 201, {"name": "second"})
    second_id = second["profile_id"]
    second_path = f"/model-profiles/{second_id}"
    assert not second["has_api_key"] and second["test_status"] == "untested"
    assert credentials.model_target(second_id) not in secret_storage
    with patch.dict(os.environ, {"OPENAI_API_KEY": "ignored-environment-key"}):
        edited = call("PATCH", second_path, data={"provider": "custom", "base_url": "http://localhost:1234/v1"})
        assert edited["base_url"] == "http://localhost:1234/v1"
        before = len(service.requests)
        assert call("POST", second_path + "/test")["usable_for_agent"]
        assert len(service.requests) - before == 3
        assert all(header is None for _, header in service.requests[before:])

    store = get_store()
    project_root = ROOT / "project"
    project_root.mkdir()
    project = call("POST", "/projects", 201, {"action": "register", "path": str(project_root)})
    project_id = project["project_id"]
    call("PATCH", "/settings", data={"default_model_profile_id": first_id})
    project_path = f"/projects/{project_id}"
    call("PATCH", project_path, data={"default_model_profile_id": second_id})

    def accept(request_id, thread_id=None, **options):
        return model_profiles.accept_run_with_model(
            store, project_id=project_id, client_request_id=request_id, thread_id=thread_id,
            task_kind="qa", prompt="Explain a concept", **options,
        )

    accepted, context = accept("req-first", thread_model_profile_id=first_id, status="queued")
    assert context is not None and context.api_key.get_secret_value() == KEY
    run_id, thread_id = accepted["run"]["run_id"], accepted["thread"]["thread_id"]
    thread_path = f"/threads/{thread_id}"
    assert accepted["run"]["model_snapshot"] == context.snapshot()
    assert call("GET", thread_path)["resolved_model"]["source"] == "thread"
    references = call("GET", first_path + "/references")
    assert references["global_default"] and references["thread_ids"] == [thread_id]
    assert references["active_run_ids"] == [run_id]
    assert call("DELETE", first_path, 409)["error"]["details"]["active_run_ids"] == [run_id]
    assert call("PATCH", thread_path, 409, {"model_profile_id": None})["error"]["code"] == "thread_busy"

    changed = call("PATCH", first_path, data={"api_key": REPLACEMENT, "request_options": {"timeout_s": 12, "temperature": 0.4},
                                             "base_url": "https://new.example.invalid/v1"})
    assert changed["test_status"] == "untested" and not any(changed["capabilities"].values())
    assert secret_storage[target] == REPLACEMENT
    old_model = make_main_model(context)
    with old_model.http_client:
        assert old_model.invoke("Reply OK").text == "OK"
    assert service.requests[-1][1] == f"Bearer {KEY}"
    assert service.requests[-1][0]["temperature"] == initial_options["temperature"]
    assert old_model.http_client.timeout.read == initial_options["timeout_s"]
    assert context.base_url == "https://api.openai.com/v1" and context.request_options == initial_options
    assert context.api_key.get_secret_value() == KEY
    assert classify_task_kind("Explain a concept", model_context=context) == "qa"
    assert service.requests[-1][0].get("tools")
    graph = get_agent({"configurable": {
        "thread_id": thread_id, "project_id": project_id, "run_id": run_id,
        "task_kind": "qa", "__is_for_execution__": True,
    }}, model_context=context)
    assert KEY not in str(graph.config)
    duplicate, duplicate_context = accept("req-first", thread_model_profile_id=first_id, status="queued")
    assert duplicate_context is None and duplicate["run"]["run_id"] == run_id
    store.update_run_status(run_id, "cancelled")

    try:
        accept("req-reject", thread_id)
    except StoreConflictError as exc:
        assert exc.code == "model_not_usable" and exc.details["source"] == "thread"
    else:
        raise AssertionError("Explicit unusable model was silently replaced")
    assert call("PATCH", thread_path, data={})["model_profile_id"] == first_id
    cleared = call("PATCH", thread_path, data={"model_profile_id": None})
    assert cleared["resolved_model"]["source"] == "project"
    assert call("PATCH", thread_path, data={"model_profile_id": second_id})["resolved_model"]["source"] == "thread"
    resumed, project_context = accept("req-project", thread_id, thread_model_profile_id=None, status="queued")
    assert project_context is not None and project_context.profile_id == second_id
    store.update_run_status(resumed["run"]["run_id"], "cancelled")
    call("PATCH", project_path, data={"default_model_profile_id": None})
    assert call("GET", thread_path)["resolved_model"]["source"] == "global"

    assert call("POST", first_path + "/test")["usable_for_agent"]
    entered, release = Event(), Event()
    real_probe = model_profiles.probe_model

    def wait_for_edit(context):
        entered.set()
        assert release.wait(8)
        return real_probe(context)

    with patch.object(model_profiles, "probe_model", side_effect=wait_for_edit), ThreadPoolExecutor(1) as pool:
        future = pool.submit(call, "POST", first_path + "/test", 409)
        try:
            assert entered.wait(8)
            changed = call("PATCH", first_path, data={"request_options": {"temperature": 0.2}})
            assert changed["test_status"] == "untested"
        finally:
            release.set()
        assert "过期" in future.result(timeout=8)["error"]["message"]
    assert store.get_model_profile(first_id)["test_status"] == "untested"

    for broken, reason in (("denied", "API Key"), ("missing", "模型名"), ("bad-address", "Base URL"), ("wrong-path", "301")):
        call("PATCH", first_path, data={"model": broken})
        failed = call("POST", first_path + "/test")
        assert failed["test_status"] == "failed" and not failed["usable_for_agent"]
        assert all(reason in result["message"] for result in failed["test_detail"].values())
    call("PATCH", first_path, data={"model": "text-only"})
    result = call("POST", first_path + "/test")
    assert result["test_detail"]["text"]["ok"] and not result["test_detail"]["tools"]["ok"]
    assert not result["usable_for_agent"]

    call("PATCH", first_path, data={"model": "stream-tools-rejected"})
    result = call("POST", first_path + "/test")
    assert result["test_detail"]["text"]["ok"] and result["test_detail"]["streaming"]["ok"]
    assert not result["test_detail"]["tools"]["ok"] and not result["usable_for_agent"]

    call("POST", project_path + "/archive")
    project_root.rmdir()
    call("PATCH", thread_path, data={"model_profile_id": second_id})
    assert call("DELETE", second_path, 409)["error"]["details"]["thread_ids"] == [thread_id]
    assert call("PATCH", thread_path, data={"model_profile_id": None})["model_profile_id"] is None
    call("DELETE", second_path, 204)

    assert call("DELETE", first_path, 409)["error"]["details"]["global_default"]
    call("PATCH", "/settings", data={"default_model_profile_id": None})
    with patch.object(credentials, "delete", side_effect=credentials.CredentialError("无法清除 Windows 凭据。")):
        pending = call("DELETE", first_path, 202)
        assert pending["deletion_pending"] and pending["deletion_error"]
        assert call("PATCH", first_path, 409, {"name": "ignored"})["error"]["code"] == "deletion_pending"
        assert call("POST", first_path + "/test", 409)["error"]["code"] == "deletion_pending"
    repair_open_business_state(store, data_dir=settings.ARH_DATA_DIR, checkpoint_db=settings.CHECKPOINT_DB_PATH)
    assert store.get_model_profile(first_id) is None and target not in secret_storage
    assert store.get_run(run_id)["model_snapshot"] == context.snapshot()
    call("DELETE", first_path, 204)

    github = "/github/credential"
    assert call("GET", github) == {"has_token": False, "token_hint": None}
    assert call("PUT", github, data={"token": GITHUB_TOKEN}) == {"has_token": True, "token_hint": "...5678"}
    assert call("PUT", github, data={"token": ""})["has_token"]
    assert resolve_github_token() == GITHUB_TOKEN
    call("DELETE", github, 204)
    call("DELETE", github, 204)
    assert resolve_github_token() is None

    disposable = call("POST", "/model-profiles", 201, {"name": "clear", "provider": "openai", "model": "test", "api_key": KEY})
    disposable_path = f"/model-profiles/{disposable['profile_id']}"
    disposable_target = credentials.model_target(disposable["profile_id"])
    with patch.object(credentials, "write", side_effect=credentials.CredentialError("无法保存 Windows 凭据。")):
        call("PATCH", disposable_path, 500, {"name": "failed change", "api_key": REPLACEMENT})
    assert secret_storage[disposable_target] == KEY
    assert store.get_model_profile(disposable["profile_id"])["name"] == "clear"
    assert not call("PATCH", disposable_path, data={"clear_api_key": True})["has_api_key"]
    assert disposable_target not in secret_storage

    for path in [*settings.DATA_DIR.glob("store.sqlite*"), *settings.LOG_DIR.glob("*.log")]:
        raw = path.read_bytes()
        assert all(secret.encode() not in raw for secret in (KEY, REPLACEMENT, GITHUB_TOKEN)), path.name


def main() -> None:
    secret_storage: dict[str, str] = {}
    service = ModelService()
    client_init = DefaultHttpxClient.__init__
    async_client_init = DefaultAsyncHttpxClient.__init__

    def mock_client_init(instance, **options):
        client_init(instance, **options, transport=httpx.MockTransport(service), trust_env=False)

    def mock_async_client_init(instance, **options):
        async_client_init(instance, **options, transport=httpx.MockTransport(service), trust_env=False)

    with (
        patch.object(credentials, "read", side_effect=secret_storage.get),
        patch.object(credentials, "write", side_effect=secret_storage.__setitem__),
        patch.object(credentials, "delete", side_effect=lambda target: secret_storage.pop(target, None)),
        patch.object(DefaultHttpxClient, "__init__", mock_client_init),
        patch.object(DefaultAsyncHttpxClient, "__init__", mock_async_client_init),
        TestClient(app, base_url="http://127.0.0.1:2024") as client,
    ):
        run(client, secret_storage, service)
    print("model profiles verification passed")


if __name__ == "__main__":
    main()
