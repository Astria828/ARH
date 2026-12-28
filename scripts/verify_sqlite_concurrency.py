from __future__ import annotations

import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.store.event_access import tool_step_id
from agent.store.sqlite_store import LocalSqliteStore


def _usable_profile(store: LocalSqliteStore) -> dict:
    profile = store.create_model_profile(
        name="Main",
        provider="openai",
        model="gpt-5",
        profile_id="profile-conc",
    )
    return store.write_model_profile_test_result(
        profile["profile_id"],
        expected_updated_at=profile["updated_at"],
        test_status="passed",
        test_detail={"text": {"ok": True}, "streaming": {"ok": True}, "tools": {"ok": True}},
        capabilities={"text": True, "streaming": True, "tools": True},
    )


def main() -> None:
    """并发写入 run_events，验证 SQLite Store 不再出现事务状态错误。"""

    db_path = Path(tempfile.mkdtemp(prefix="arh-conc-")) / "store.sqlite"
    store = LocalSqliteStore(db_path)
    try:
        profile = _usable_profile(store)
        store.insert_project(
            name="conc",
            root_path=r"C:\work\conc",
            root_path_key=r"c:\work\conc",
            project_id="project-conc",
        )
        accepted = store.accept_run(
            project_id="project-conc",
            prompt="并发写入验证",
            client_request_id=str(uuid4()),
            task_kind="qa",
            model_snapshot={
                "profile_id": profile["profile_id"],
                "name": profile["name"],
                "provider": profile["provider"],
                "protocol": profile["protocol"],
                "base_url": profile["base_url"],
                "model": profile["model"],
                "capabilities": profile["capabilities"],
                "request_options": profile["request_options"],
            },
            run_id="run-conc",
        )
        run_id = accepted["run"]["run_id"]
        baseline = accepted["run"]["last_seq"]

        def write_event(index: int) -> None:
            store.upsert_run_event(
                run_id,
                step_id=tool_step_id(f"conc-{index}"),
                kind="tool_end",
                payload={"name": "probe", "output": str(index)},
                status="completed",
            )

        with ThreadPoolExecutor(max_workers=12) as executor:
            list(executor.map(write_event, range(120)))

        snapshot = store.get_run_event_snapshot(run_id, after_seq=baseline)
        if len(snapshot["events"]) != 120:
            raise AssertionError(
                f"并发事件数量不正确：expected=120 actual={len(snapshot['events'])} cursor={snapshot['cursor']}"
            )
        if snapshot["cursor"] != baseline + 120:
            raise AssertionError(f"last_seq 未按并发写入递增：{snapshot['cursor']}")
    finally:
        store.close()
    print("sqlite concurrency verification passed")


if __name__ == "__main__":
    main()
