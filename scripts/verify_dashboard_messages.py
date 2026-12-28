"""The dashboard keeps short and repeated business messages with stable IDs."""

import sys
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.api.dashboard_routes import _thread_payload


def main():
    store = Mock()
    store.get_latest_thread_plan.return_value = None
    store.list_runs.return_value = []
    store.list_thread_messages.return_value = [
        {"message_id": key, "run_id": "run", "step_id": f"message:{key}", "seq": index,
         "message_index": index, "author": "agent", "content": "好", "created_at": "now", "complete": complete}
        for index, (key, complete) in enumerate((("a1", True), ("a2", False)), 1)
    ]
    thread = {
        "thread_id": "thread", "project_id": "project", "title": "历史", "latest_run_id": "run",
        "latest_run_status": "failed", "created_at": "now", "updated_at": "now",
        "deletion_pending": False, "deletion_error": None, "model_profile_id": None,
    }
    with patch("agent.api.dashboard_routes.get_store", return_value=store), patch(
        "agent.api.dashboard_routes.resolved_model_payload", return_value=None,
    ):
        payload = _thread_payload(thread)
        assert [(m["message_id"], m["content"], m["complete"]) for m in payload["messages"]] == [
            ("a1", "好", True), ("a2", "好", False),
        ]
        assert _thread_payload({**thread, "deletion_pending": True})["messages"] == []
    print("dashboard message verification passed")


if __name__ == "__main__":
    main()
