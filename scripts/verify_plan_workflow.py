"""Verify that dashboard plans come from the latest saved business plan."""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.api.dashboard_routes import _thread_payload
from agent.core.runtime import _build_agent_user_content


def main():
    plan = {"plan_id": "plan-new", "run_id": "run", "status": "ready",
            "plan_text": "先编写测试。是否确认实施该方案？", "prompt": "添加功能"}
    store = Mock()
    store.get_latest_thread_plan.return_value = plan
    store.list_runs.return_value = []
    store.list_thread_messages.return_value = []
    thread = {"thread_id": "thread", "project_id": "project", "title": "方案", "latest_run_id": "run",
              "latest_run_status": "completed", "created_at": "now", "updated_at": "now",
              "deletion_pending": False, "deletion_error": None, "model_profile_id": None}
    with patch("agent.api.dashboard_routes.get_store", return_value=store), patch(
        "agent.api.dashboard_routes.resolved_model_payload", return_value=None,
    ):
        payload = _thread_payload(thread)
    assert payload["latest_run_status"] == "completed"
    assert payload["latest_plan"]["plan_id"] == "plan-new"
    assert payload["latest_plan"]["plan_text"] == plan["plan_text"]
    content = _build_agent_user_content(prompt=plan["prompt"], display_prompt="确认实施",
                                        task_kind="coding", approved_plan=plan["plan_text"])
    assert plan["plan_text"] in content and plan["prompt"] in content
    print("plan workflow verification passed")


if __name__ == "__main__":
    main()
