"""验证 B2 项目 HTTP 接口：鉴权、路径状态码、创建失败、活动运行和文件夹选择。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import uuid
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

VERIFY_ROOT = Path(tempfile.mkdtemp(prefix="arh-b2-"))
VERIFY_DATA_DIR = VERIFY_ROOT / "arh-data"
VERIFY_WORK = VERIFY_ROOT / "work"
VERIFY_DATA_DIR.mkdir()
VERIFY_WORK.mkdir()
os.environ["ARH_DATA_DIR"] = str(VERIFY_DATA_DIR)
os.environ["ARH_DISABLE_SINGLE_INSTANCE"] = "1"
os.environ["ARH_HOST"] = "127.0.0.1"
os.environ["ARH_PORT"] = "2024"
os.environ["ARH_UI_PORT"] = "3000"

from fastapi.testclient import TestClient  # noqa: E402

import agent.core.folder_picker as folder_picker  # noqa: E402
from agent.app import app  # noqa: E402
from agent.core import settings  # noqa: E402
from agent.core.graph import get_store  # noqa: E402
from agent.store.errors import StoreConflictError  # noqa: E402


def assert_status(name: str, actual: int, expected: int, payload: object | None = None) -> None:
    if actual != expected:
        raise AssertionError(f"{name}: expected HTTP {expected}, got {actual}, body={payload}")


def assert_error(name: str, response, code: str, status: int) -> dict:
    assert_status(name, response.status_code, status, response.text)
    body = response.json()
    actual = (body.get("error") or {}).get("code")
    if actual != code:
        raise AssertionError(f"{name}: expected error.code {code}, got {body}")
    return body["error"]


def assert_project(name: str, body: dict, *, project_id: str | None = None) -> None:
    required = {
        "project_id",
        "name",
        "root_path",
        "status",
        "default_model_profile_id",
        "path_accessible",
        "created_at",
        "updated_at",
        "archived_at",
    }
    if set(body) != required:
        raise AssertionError(f"{name}: project fields {sorted(body)}")
    if "root_path_key" in body:
        raise AssertionError(f"{name}: root_path_key must not be returned")
    if project_id is not None and body["project_id"] != project_id:
        raise AssertionError(f"{name}: project_id {body['project_id']}")


def main() -> None:
    if settings.ARH_DATA_DIR != VERIFY_DATA_DIR.resolve():
        raise AssertionError(f"ARH_DATA_DIR was not the verify temp dir: {settings.ARH_DATA_DIR}")
    folder_picker.probe_folder_dialog()
    with TestClient(app, base_url="http://127.0.0.1:2024") as client:
        _run(client)
    print("verify_project_api: ok")


def _run(client: TestClient) -> None:
    token = getattr(client.app.state, "session_token", None)
    if not token:
        raise AssertionError("lifespan did not generate a session token")
    auth = {"Authorization": f"Bearer {token}"}

    missing = client.get("/dashboard/api/projects")
    assert_error("no token", missing, "unauthenticated", 401)
    denied = client.get(
        "/dashboard/api/projects",
        headers={**auth, "Origin": "http://evil.example"},
    )
    assert_error("bad origin", denied, "origin_denied", 403)

    listed = client.get("/dashboard/api/projects", headers=auth)
    assert_status("empty list", listed.status_code, 200, listed.text)
    if listed.json() != []:
        raise AssertionError(f"empty list: {listed.json()}")
    bad_status = client.get("/dashboard/api/projects?status=nope", headers=auth)
    assert_error("bad status", bad_status, "invalid_request", 400)

    marker_dir = VERIFY_WORK / "项目 甲"
    marker_dir.mkdir()
    marker = marker_dir / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    before_names = sorted(path.name for path in marker_dir.iterdir())
    created = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(marker_dir) + "\\"},
    )
    assert_status("register", created.status_code, 201, created.text)
    project = created.json()
    assert_project("register", project)
    if project["name"] != "项目 甲" or project["status"] != "active" or project["path_accessible"] is not True:
        raise AssertionError(f"register payload: {project}")
    if not project["root_path"].endswith("项目 甲"):
        raise AssertionError(f"register path: {project['root_path']}")
    project_id = project["project_id"]
    if sorted(path.name for path in marker_dir.iterdir()) != before_names or marker.read_text(encoding="utf-8") != "keep":
        raise AssertionError("register changed the directory")

    again = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(marker_dir).replace("\\", "/")},
    )
    duplicate = assert_error("duplicate", again, "project_path_duplicate", 409)
    if duplicate["details"].get("project_id") != project_id or duplicate["details"].get("restorable") is not False:
        raise AssertionError(f"duplicate details: {duplicate}")

    child = marker_dir / "nested"
    child.mkdir()
    overlap = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(child)},
    )
    overlap_error = assert_error("overlap", overlap, "project_path_overlap", 422)
    if overlap_error["details"].get("relation") != "contained":
        raise AssertionError(f"overlap details: {overlap_error}")

    internal = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(settings.ARH_DATA_DIR)},
    )
    internal_error = assert_error("data dir", internal, "project_path_forbidden_internal", 422)
    if internal_error["details"].get("scope") != "data":
        raise AssertionError(f"internal details: {internal_error}")
    program = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(settings.PROJECT_ROOT)},
    )
    assert_error("program dir", program, "project_path_forbidden_internal", 422)
    relative = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": "projects\\demo"},
    )
    assert_error("relative", relative, "invalid_request", 400)
    missing_project = client.get("/dashboard/api/projects/missing", headers=auth)
    assert_error("missing project", missing_project, "not_found", 404)

    parent = VERIFY_WORK / "parents"
    parent.mkdir()
    empty = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "create", "parent_path": str(parent), "folder_name": "空 目录"},
    )
    assert_status("create", empty.status_code, 201, empty.text)
    empty_body = empty.json()
    assert_project("create", empty_body)
    empty_path = Path(empty_body["root_path"])
    if empty_body["name"] != "空 目录" or list(empty_path.iterdir()):
        raise AssertionError(f"create was not an empty directory: {empty_body}")
    blank_name = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "create", "parent_path": str(parent), "folder_name": "空白名", "name": "  "},
    )
    assert_error("blank create name", blank_name, "invalid_request", 400)
    if (parent / "空白名").exists():
        raise AssertionError("invalid project name left a directory")
    bad_name = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "create", "parent_path": str(parent), "folder_name": "数字名", "name": 1},
    )
    assert_error("non-string create name", bad_name, "invalid_request", 400)
    if (parent / "数字名").exists():
        raise AssertionError("invalid project name left a directory")

    occupied = parent / "已有"
    occupied.mkdir()
    (occupied / "file.txt").write_text("stay", encoding="utf-8")
    exists = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "create", "parent_path": str(parent), "folder_name": "已有"},
    )
    assert_error("target exists", exists, "project_target_exists", 409)
    if (occupied / "file.txt").read_text(encoding="utf-8") != "stay":
        raise AssertionError("existing target was modified")

    store = get_store()
    original_insert = store.insert_project

    def fail_insert(**kwargs):
        raise RuntimeError("simulated store failure")

    store.insert_project = fail_insert
    try:
        failed = client.post(
            "/dashboard/api/projects",
            headers=auth,
            json={"action": "create", "parent_path": str(parent), "folder_name": "半成品"},
        )
    finally:
        store.insert_project = original_insert
    failed_error = assert_error("storage failed", failed, "storage_failed", 500)
    kept = Path(failed_error["details"]["path"])
    if not kept.is_dir():
        raise AssertionError("created directory was removed after store failure")
    ids = [item["project_id"] for item in client.get("/dashboard/api/projects", headers=auth).json()]
    if any(item["root_path"] == str(kept) for item in client.get("/dashboard/api/projects", headers=auth).json()):
        raise AssertionError("failed create was stored")
    recovered = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(kept), "name": "补登记"},
    )
    assert_status("register kept directory", recovered.status_code, 201, recovered.text)
    del ids

    renamed = client.patch(
        f"/dashboard/api/projects/{project_id}",
        headers=auth,
        json={"name": "显示名"},
    )
    assert_status("rename", renamed.status_code, 200, renamed.text)
    if renamed.json()["name"] != "显示名" or renamed.json()["root_path"] != project["root_path"]:
        raise AssertionError(f"rename changed path: {renamed.json()}")
    if marker_dir.name != "项目 甲":
        raise AssertionError("rename changed the disk folder")
    rejected = client.patch(
        f"/dashboard/api/projects/{project_id}",
        headers=auth,
        json={"root_path": str(parent)},
    )
    assert_error("patch path", rejected, "invalid_request", 400)
    empty_patch = client.patch(f"/dashboard/api/projects/{project_id}", headers=auth, json={})
    assert_error("empty patch", empty_patch, "invalid_request", 400)

    profile = store.create_model_profile(name="verify", provider="openai", model="gpt-test")
    with_default = client.patch(
        f"/dashboard/api/projects/{project_id}",
        headers=auth,
        json={"default_model_profile_id": profile["profile_id"]},
    )
    assert_status("set default", with_default.status_code, 200, with_default.text)
    if with_default.json()["default_model_profile_id"] != profile["profile_id"]:
        raise AssertionError(f"default model: {with_default.json()}")
    cleared = client.patch(
        f"/dashboard/api/projects/{project_id}",
        headers=auth,
        json={"default_model_profile_id": None},
    )
    assert_status("clear default", cleared.status_code, 200, cleared.text)
    if cleared.json()["default_model_profile_id"] is not None:
        raise AssertionError(f"clear default: {cleared.json()}")

    moved = VERIFY_WORK / "moved"
    moved.mkdir()
    (moved / "from-old.txt").write_text("old", encoding="utf-8")
    relinked = client.post(
        f"/dashboard/api/projects/{project_id}/relink",
        headers=auth,
        json={"path": str(moved)},
    )
    assert_status("relink", relinked.status_code, 200, relinked.text)
    if relinked.json()["project_id"] != project_id or not relinked.json()["root_path"].endswith("moved"):
        raise AssertionError(f"relink: {relinked.json()}")
    if marker.read_text(encoding="utf-8") != "keep":
        raise AssertionError("relink moved files")

    archived = client.post(f"/dashboard/api/projects/{project_id}/archive", headers=auth)
    assert_status("archive", archived.status_code, 200, archived.text)
    if archived.json()["status"] != "archived" or not archived.json()["archived_at"]:
        raise AssertionError(f"archive: {archived.json()}")
    active_ids = [item["project_id"] for item in client.get("/dashboard/api/projects", headers=auth).json()]
    if project_id in active_ids:
        raise AssertionError("archived project still in the active list")
    archived_dup = client.post(
        "/dashboard/api/projects",
        headers=auth,
        json={"action": "register", "path": str(moved)},
    )
    archived_error = assert_error("archived duplicate", archived_dup, "project_path_duplicate", 409)
    if archived_error["details"].get("restorable") is not True or "恢复" not in archived_error["message"]:
        raise AssertionError(f"archived duplicate: {archived_error}")

    shutil.rmtree(moved)
    blocked = client.post(f"/dashboard/api/projects/{project_id}/restore", headers=auth)
    assert_error("restore missing", blocked, "project_path_missing", 422)
    still = client.get(f"/dashboard/api/projects/{project_id}", headers=auth).json()
    if still["status"] != "archived" or still["path_accessible"] is not False:
        raise AssertionError(f"restore changed archived project: {still}")
    moved.mkdir()
    restored = client.post(f"/dashboard/api/projects/{project_id}/restore", headers=auth)
    assert_status("restore", restored.status_code, 200, restored.text)
    if restored.json()["status"] != "active" or restored.json()["archived_at"] is not None:
        raise AssertionError(f"restore: {restored.json()}")

    _verify_busy(client, auth, store, project_id, moved)
    _verify_browse(client, auth, parent)
    _verify_duplicate_race(store)
    removed = client.delete(f"/dashboard/api/projects/{project_id}", headers=auth)
    assert_status("no hard delete", removed.status_code, 405, removed.text)
    if client.get(f"/dashboard/api/projects/{project_id}", headers=auth).status_code != 200:
        raise AssertionError("delete removed the project")


def _verify_busy(client: TestClient, auth: dict[str, str], store, project_id: str, current: Path) -> None:
    profile = store.create_model_profile(name="busy", provider="openai", model="gpt-test")
    store.write_model_profile_test_result(
        profile["profile_id"],
        expected_updated_at=profile["updated_at"],
        test_status="passed",
        test_detail={"text": {"ok": True}, "streaming": {"ok": True}, "tools": {"ok": True}},
        capabilities={"text": True, "streaming": True, "tools": True},
    )
    store.accept_run(
        project_id=project_id,
        prompt="保持忙碌",
        client_request_id=str(uuid.uuid4()),
        task_kind="qa",
        status="queued",
        queued_reason="verify",
        model_snapshot={
            "profile_id": profile["profile_id"],
            "name": profile["name"],
            "provider": "openai",
            "protocol": "openai_chat_completions",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-test",
            "capabilities": {"text": True, "streaming": True, "tools": True},
            "request_options": {},
        },
    )
    other = VERIFY_WORK / "busy-target"
    other.mkdir()
    busy_relink = client.post(
        f"/dashboard/api/projects/{project_id}/relink",
        headers=auth,
        json={"path": str(other)},
    )
    assert_error("busy relink", busy_relink, "project_busy", 409)
    busy_archive = client.post(f"/dashboard/api/projects/{project_id}/archive", headers=auth)
    assert_error("busy archive", busy_archive, "project_busy", 409)
    current_body = client.get(f"/dashboard/api/projects/{project_id}", headers=auth).json()
    if current_body["status"] != "active" or Path(current_body["root_path"]) != current.resolve():
        raise AssertionError(f"busy project changed: {current_body}")


def _verify_browse(client: TestClient, auth: dict[str, str], parent: Path) -> None:
    before = len(client.get("/dashboard/api/projects?status=all", headers=auth).json())

    def cancel(_title: str) -> str | None:
        return None

    folder_picker.show_folder_dialog = cancel
    cancelled = client.post("/dashboard/api/projects/browse", headers=auth, json={"purpose": "existing"})
    assert_status("browse cancel", cancelled.status_code, 200, cancelled.text)
    if cancelled.json() != {"cancelled": True}:
        raise AssertionError(f"browse cancel: {cancelled.json()}")

    chosen = parent / "browse-me"
    chosen.mkdir()

    def choose(_title: str) -> str | None:
        return str(chosen)

    folder_picker.show_folder_dialog = choose
    selected = client.post("/dashboard/api/projects/browse", headers=auth, json={"purpose": "parent"})
    assert_status("browse path", selected.status_code, 200, selected.text)
    body = selected.json()
    if body.get("cancelled") is not False or Path(body.get("path", "")) != chosen.resolve():
        raise AssertionError(f"browse path: {body}")
    after = len(client.get("/dashboard/api/projects?status=all", headers=auth).json())
    if after != before:
        raise AssertionError("browse created a project")
    bad_purpose = client.post("/dashboard/api/projects/browse", headers=auth, json={"purpose": "file"})
    assert_error("browse purpose", bad_purpose, "invalid_request", 400)


def _verify_duplicate_race(store) -> None:
    key = r"c:\arh-b2-race"
    store.insert_project(name="race", root_path=r"C:\arh-b2-race", root_path_key=key, project_id="race-project")
    real = store._fetch_project_by_root_path_key
    calls = {"n": 0}

    def hide_first(root_path_key: str):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real(root_path_key)

    store._fetch_project_by_root_path_key = hide_first
    try:
        try:
            store.insert_project(name="race-2", root_path=r"C:\arh-b2-race", root_path_key=key)
        except StoreConflictError as exc:
            if exc.code != "project_path_duplicate":
                raise AssertionError(f"race code: {exc.code}") from exc
            if exc.details.get("project_id") != "race-project" or exc.details.get("status") != "active":
                raise AssertionError(f"race details: {exc.details}") from exc
            if exc.details.get("restorable") is not False:
                raise AssertionError(f"race restorable: {exc.details}") from exc
        else:
            raise AssertionError("unique index race was not converted")
    finally:
        store._fetch_project_by_root_path_key = real
    if calls["n"] < 2:
        raise AssertionError("race did not reach the unique index")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        shutil.rmtree(VERIFY_ROOT, ignore_errors=True)
        raise
