from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

VERIFY_DATA_DIR = Path(tempfile.mkdtemp(prefix="arh-phase0-"))
os.environ["ARH_DATA_DIR"] = str(VERIFY_DATA_DIR)
os.environ["ARH_DISABLE_SINGLE_INSTANCE"] = "1"
os.environ["ARH_HOST"] = "127.0.0.1"
os.environ["ARH_PORT"] = "2024"
os.environ["ARH_UI_PORT"] = "3000"

from fastapi.testclient import TestClient  # noqa: E402

from agent.app import app  # noqa: E402
from agent.core import settings  # noqa: E402
from agent.core.migrations import (  # noqa: E402
    BUSINESS_TABLES,
    FORBIDDEN_TABLES,
    FORBIDDEN_THREAD_COLUMNS,
    LegacyTeachingStoreError,
    Migration,
    apply_business_migrations,
    get_schema_version,
)


def assert_status(name: str, actual: int, expected: int) -> None:
    if actual != expected:
        raise AssertionError(f"{name}: expected HTTP {expected}, got {actual}")


def assert_error_code(name: str, response, code: str) -> None:
    payload = response.json()
    actual = (payload.get("error") or {}).get("code")
    if actual != code:
        raise AssertionError(f"{name}: expected error.code {code}, got {payload}")


_GITEE_RUNTIME_ALLOWLIST = {
    Path("agent/store/config_access.py"),
    Path("agent/core/checkpoint_history.py"),
}
_SOURCE_SUFFIXES = {
    ".py",
    ".vue",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".css",
    ".html",
    ".json",
}


def _assert_no_gitee_runtime() -> None:
    """运行时 Python 与当前前端源码不得再有 Gitee 默认流程。"""

    loaded = sorted(name for name in sys.modules if "gitee" in name.lower())
    if loaded:
        raise AssertionError(f"loaded modules still include gitee: {loaded}")

    unexpected: list[str] = []
    seen_allowed: set[Path] = set()

    def consider(path: Path) -> None:
        if not path.is_file() or path.suffix.lower() not in _SOURCE_SUFFIXES:
            return
        if "__pycache__" in path.parts or "node_modules" in path.parts:
            return
        text = path.read_text(encoding="utf-8")
        if "gitee" not in text.lower() and "msb-goldbin" not in text.lower():
            return
        relative = path.relative_to(PROJECT_ROOT)
        if relative in _GITEE_RUNTIME_ALLOWLIST:
            seen_allowed.add(relative)
            return
        unexpected.append(str(relative))

    for path in (PROJECT_ROOT / "agent").rglob("*"):
        consider(path)
    for path in (PROJECT_ROOT / "ui" / "src").rglob("*"):
        consider(path)
    for path in (
        PROJECT_ROOT / "ui" / "index.html",
        PROJECT_ROOT / "ui" / "vite.config.js",
        PROJECT_ROOT / "ui" / "package.json",
    ):
        consider(path)

    named = [
        str(path.relative_to(PROJECT_ROOT))
        for root in (PROJECT_ROOT / "agent", PROJECT_ROOT / "ui" / "src")
        for path in root.rglob("*")
        if path.is_file() and "gitee" in path.name.lower()
    ]
    if named:
        raise AssertionError(f"gitee-named runtime files remain: {named}")
    if unexpected:
        raise AssertionError(f"unexpected gitee text in runtime or frontend: {unexpected}")
    missing = sorted(str(path) for path in _GITEE_RUNTIME_ALLOWLIST - seen_allowed)
    if missing:
        raise AssertionError(f"allowed gitee leftovers were not found: {missing}")

    config = (PROJECT_ROOT / "agent" / "store" / "config_access.py").read_text(encoding="utf-8")
    if '"gitee_token"' not in config:
        raise AssertionError("config_access must keep rejecting the gitee_token field name")
    history = (PROJECT_ROOT / "agent" / "core" / "checkpoint_history.py").read_text(encoding="utf-8")
    if "Gitee 仓库地址：" not in history:
        raise AssertionError("checkpoint history must keep splitting the legacy marker")

    pyproject = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    for banned in ("pygithub", "github3", "keyring"):
        if banned in pyproject:
            raise AssertionError(f"pyproject gained dependency {banned}")


def main() -> None:
    if PROJECT_ROOT in settings.ARH_DATA_DIR.parents or settings.ARH_DATA_DIR == PROJECT_ROOT / "data":
        raise AssertionError(f"ARH_DATA_DIR must not default into the repo: {settings.ARH_DATA_DIR}")
    if settings.ARH_DATA_DIR != VERIFY_DATA_DIR.resolve():
        raise AssertionError(f"ARH_DATA_DIR was not the verify temp dir: {settings.ARH_DATA_DIR}")
    if "ai_workspace" in str(settings.WORKSPACE_ROOT).lower() and str(settings.WORKSPACE_ROOT).startswith("E:\\"):
        raise AssertionError("default workspace must not be E:\\ai_workspace")
    _assert_no_gitee_runtime()

    with TestClient(app, base_url="http://127.0.0.1:2024") as client:
        _run_http_checks(client)


def _run_http_checks(client: TestClient) -> None:
    token = getattr(client.app.state, "session_token", None)
    if not token:
        raise AssertionError("lifespan did not generate a session token")
    auth = {"Authorization": f"Bearer {token}"}

    health = client.get("/health")
    assert_status("health", health.status_code, 200)
    body = health.json()
    if body.get("name") != "ARH":
        raise AssertionError(f"health name: {body}")
    if "store_ok" not in body or body.get("ok") is not True:
        raise AssertionError(f"health payload: {body}")
    for leaked in ("project_root", "workspace_root", "checkpoint_db", "store_db", "log_dir", "has_gitee_token"):
        if leaked in body:
            raise AssertionError(f"health leaked field {leaked}: {body}")

    store_path = settings.STORE_DB_PATH
    if get_schema_version(store_path) != 1:
        raise AssertionError(f"schema version should be 1, got {get_schema_version(store_path)}")
    conn = sqlite3.connect(str(store_path))
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        thread_columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(threads)").fetchall()
        }
    finally:
        conn.close()
    if "schema_migrations" not in tables:
        raise AssertionError("schema_migrations was not created")
    missing = [name for name in BUSINESS_TABLES if name not in tables]
    if missing:
        raise AssertionError(f"missing business tables: {missing}")
    leaked = [name for name in FORBIDDEN_TABLES if name in tables]
    if leaked:
        raise AssertionError(f"forbidden teaching tables present: {leaked}")
    leaked_cols = [name for name in FORBIDDEN_THREAD_COLUMNS if name in thread_columns]
    if leaked_cols:
        raise AssertionError(f"threads still has teaching columns: {leaked_cols}")
    if (PROJECT_ROOT / "data" / "store.sqlite").exists():
        # 历史教学库可保留，但不能被本次验证当作正式库打开。
        pass

    assert_status("session without token", client.get("/dashboard/api/session").status_code, 401)
    session = client.get("/dashboard/api/session", headers=auth)
    assert_status("session with token", session.status_code, 200)
    if session.json() != {"ok": True}:
        raise AssertionError(f"session payload: {session.json()}")

    denied = client.get(
        "/dashboard/api/session",
        headers={**auth, "Origin": "http://evil.example"},
    )
    assert_status("bad origin", denied.status_code, 403)
    assert_error_code("bad origin", denied, "origin_denied")

    null_origin = client.get(
        "/dashboard/api/session",
        headers={**auth, "Origin": "null"},
    )
    assert_status("null origin", null_origin.status_code, 403)

    threads = client.get("/dashboard/api/threads", headers=auth)
    assert_status("threads", threads.status_code, 200)
    if threads.json() != []:
        raise AssertionError(f"A1 threads list should stay empty, got {threads.json()}")

    stream = client.post(
        "/dashboard/api/threads/stream-message",
        headers=auth,
        json={"content": "hello", "repo": "https://gitee.com/msb-goldbin/ai_coding.git"},
    )
    assert_status("legacy stream-message", stream.status_code, 400)
    assert_error_code("legacy stream-message", stream, "invalid_request")

    existing = client.post(
        "/dashboard/api/threads/thread-legacy/stream-message",
        headers=auth,
        json={"content": "hello", "repo": "https://gitee.com/msb-goldbin/ai_coding.git"},
    )
    assert_status("legacy thread stream-message", existing.status_code, 400)
    assert_error_code("legacy thread stream-message", existing, "invalid_request")

    removed = client.delete("/dashboard/api/threads/thread-legacy", headers=auth)
    assert_status("unknown thread delete", removed.status_code, 404)
    assert_error_code("unknown thread delete", removed, "not_found")

    cors_resp = client.options(
        "/dashboard/api/session",
        headers={
            "Origin": "http://127.0.0.1:3000",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert_status("dashboard cors preflight", cors_resp.status_code, 200)
    if cors_resp.headers.get("access-control-allow-origin") != "http://127.0.0.1:3000":
        raise AssertionError("dashboard cors preflight did not allow frontend origin")

    sample = Path(tempfile.mkdtemp(prefix="arh-mig-")) / "store.sqlite"
    apply_business_migrations(sample)
    if get_schema_version(sample) != 1:
        raise AssertionError("init schema version should be 1")
    apply_business_migrations(sample)
    if get_schema_version(sample) != 1:
        raise AssertionError("init migration must be idempotent")
    apply_business_migrations(
        sample,
        [Migration(2, "probe", "CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY);")],
    )
    if get_schema_version(sample) != 2:
        raise AssertionError("sequential migrations did not record version 2")
    apply_business_migrations(
        sample,
        [Migration(2, "probe", "CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY);")],
    )
    if get_schema_version(sample) != 2:
        raise AssertionError("migrations must be idempotent")

    legacy = Path(tempfile.mkdtemp(prefix="arh-legacy-")) / "store.sqlite"
    legacy_conn = sqlite3.connect(str(legacy))
    legacy_conn.execute("CREATE TABLE threads (thread_id TEXT, repo_url TEXT)")
    legacy_conn.commit()
    legacy_conn.close()
    try:
        apply_business_migrations(legacy)
    except LegacyTeachingStoreError:
        pass
    else:
        raise AssertionError("legacy teaching store must be rejected")

    print("backend verification passed")
    print(json.dumps({"arh_data_dir": str(settings.ARH_DATA_DIR), "store": str(settings.STORE_DB_PATH)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
