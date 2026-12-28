"""验证 B4：Agent 按 project_id 装配，仓库地址不能决定项目根。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

from deepagents.backends.utils import create_file_data

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

VERIFY_ROOT = Path(tempfile.mkdtemp(prefix="arh-b4-"))
os.environ["ARH_DATA_DIR"] = str(VERIFY_ROOT / "arh-data")
os.environ["ARH_DISABLE_SINGLE_INSTANCE"] = "1"
(VERIFY_ROOT / "arh-data").mkdir()

from agent.core.middleware.context_injection import build_project_context_notice  # noqa: E402
from agent.core.middleware.tool_sanitize import sanitize_tool_kwargs  # noqa: E402
from agent.core.projects import resolve_existing_directory  # noqa: E402
from agent.core.persistence import make_langgraph_store  # noqa: E402
from agent.core.repo_memory import (  # noqa: E402
    PROJECT_MEMORY_STORE_KEY, PROJECT_MEMORY_VIRTUAL_PATH,
    get_project_memory, project_memory_namespace, save_project_memory,
)
from agent.core.settings import LANGGRAPH_STORE_DB_PATH  # noqa: E402
from agent.server import ProjectRunError, prepare_project_execution  # noqa: E402
from agent.core.graph import get_langgraph_store, get_store  # noqa: E402


def check(name: str, condition: bool, detail: object = None) -> None:
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def main() -> None:
    try:
        _run()
    finally:
        shutil.rmtree(VERIFY_ROOT, ignore_errors=True)
    print("verify_project_agent: ok")


def _run() -> None:
    project_a = VERIFY_ROOT / "项目 甲"
    project_b = VERIFY_ROOT / "other"
    project_a.mkdir()
    project_b.mkdir()
    (project_a / "keep.txt").write_text("from-a", encoding="utf-8")
    store = get_store()
    _insert(store, "project-a", "项目 甲", project_a)
    _insert(store, "project-b", "other", project_b)
    memory_store = get_langgraph_store()
    legacy = "## 已知约定\n- 项目甲保存了旧版记忆。"
    memory_store.put(project_memory_namespace("project-a"), PROJECT_MEMORY_STORE_KEY, create_file_data(legacy))

    ignored_root = str(project_b)
    prepared = prepare_project_execution(
        {
            "project_id": "project-a",
            "run_id": "run-a",
            "task_kind": "qa",
            "project_root": ignored_root,
            "repo_url": "https://gitee.com/example/ignored.git",
        }
    )
    read_file = prepared["files"].read("/project/keep.txt")
    check("uses registered root", read_file.file_data is not None and read_file.file_data["content"] == "from-a", read_file)
    check("read mode", prepared["permission_mode"] == "read", prepared["permission_mode"])
    names = sorted(path.name for path in project_a.iterdir())
    check("project dir unchanged", names == ["keep.txt"], names)

    other = prepare_project_execution(
        {"project_id": "project-b", "run_id": "run-b", "task_kind": "coding"}
    )
    check("separate backend", prepared["files"] is not other["files"])
    missing = other["files"].read("/project/keep.txt")
    check("other project file", missing.file_data is None, missing)
    check("write mode", other["permission_mode"] == "write")

    notice = build_project_context_notice(
        project_name=prepared["project"]["name"],
        permission_mode=prepared["permission_mode"],
        memory_content=prepared["memory_content"],
    )
    check("context path", "虚拟路径：/project" in notice and "项目 甲" in notice and "权限：只读" in notice, notice)
    check("context hides disk path", str(project_a) not in notice and "gitee.com" not in notice, notice)
    assert prepared["memory_content"] == legacy and prepared["memory_enabled"]
    remembered = prepared["composite"].read(PROJECT_MEMORY_VIRTUAL_PATH)
    assert remembered.file_data["content"] == legacy
    assert prepared["composite"].write("/memories/other.md", "denied").error is not None
    assert other["composite"].read(PROJECT_MEMORY_VIRTUAL_PATH).file_data is None
    paused = save_project_memory(memory_store, "project-a", expected_revision=0, enabled=False)
    disabled = prepare_project_execution({"project_id": "project-a", "run_id": "disabled", "task_kind": "coding"})
    assert not disabled["memory_enabled"] and not disabled["memory_content"]
    assert disabled["composite"].read(PROJECT_MEMORY_VIRTUAL_PATH).file_data is None
    assert get_project_memory(memory_store, "project-a").content == legacy

    sanitized = sanitize_tool_kwargs(
        "write_file",
        {
            "project_id": "project-b",
            "project_root": ignored_root,
            "root_path": ignored_root,
            "run_id": "other-run",
            "file_path": "/project/keep.txt",
        },
        backend=prepared["files"],
    )
    check(
        "tool cannot override identity",
        "project_id" not in sanitized and "project_root" not in sanitized and sanitized["file_path"] == "/project/keep.txt",
        sanitized,
    )

    store.archive_project("project-b")
    try:
        prepare_project_execution({"project_id": "project-b", "run_id": "run-b2", "task_kind": "qa"})
    except ProjectRunError as exc:
        check("archived rejected", exc.code == "project_archived", exc.code)
    else:
        raise AssertionError("archived project was assembled")

    relinked = VERIFY_ROOT / "rebound"
    relinked.mkdir()
    resolved = resolve_existing_directory(str(relinked))
    store.relink_project("project-a", root_path=resolved.path, root_path_key=resolved.path_key)
    reopened = make_langgraph_store(LANGGRAPH_STORE_DB_PATH)
    assert get_project_memory(reopened, "project-a") == paused
    resumed = save_project_memory(reopened, "project-a", expected_revision=paused.revision, enabled=True)
    rebound = prepare_project_execution({"project_id": "project-a", "run_id": "rebound", "task_kind": "qa"})
    assert rebound["memory_enabled"] and rebound["memory_content"] == legacy
    cleared = save_project_memory(memory_store, "project-a", expected_revision=resumed.revision, content="")
    after_clear = prepare_project_execution({"project_id": "project-a", "run_id": "after-clear", "task_kind": "qa"})
    assert not after_clear["memory_content"] and get_project_memory(memory_store, "project-a") == cleared

    original = resolve_existing_directory(str(project_a))
    store.relink_project("project-a", root_path=original.path, root_path_key=original.path_key)
    shutil.rmtree(project_a)
    try:
        prepare_project_execution({"project_id": "project-a", "run_id": "run-a2", "task_kind": "qa"})
    except ProjectRunError as exc:
        check("missing path rejected", exc.code == "project_path_missing", exc.code)
    else:
        raise AssertionError("missing project path was assembled")


def _insert(store, project_id: str, name: str, path: Path) -> None:
    resolved = resolve_existing_directory(str(path))
    store.insert_project(
        project_id=project_id,
        name=name,
        root_path=resolved.path,
        root_path_key=resolved.path_key,
    )


if __name__ == "__main__":
    main()
