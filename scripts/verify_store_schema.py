from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.migrations import (  # noqa: E402
    BUSINESS_TABLES,
    FORBIDDEN_TABLES,
    FORBIDDEN_THREAD_COLUMNS,
    LegacyTeachingStoreError,
    Migration,
    apply_business_migrations,
    get_schema_version,
)
from agent.store.config_access import OPENAI_DEFAULT_BASE_URL, utc_now  # noqa: E402
from agent.store.errors import StoreConflictError, StoreNotFoundError, StoreValidationError  # noqa: E402
from agent.store.event_access import MESSAGE_BODY_MAX_BYTES, message_step_id, tool_step_id  # noqa: E402
from agent.store.run_access import permission_mode_for_task_kind  # noqa: E402
from agent.store.sqlite_store import LocalSqliteStore  # noqa: E402

EXPECTED_COLUMNS: dict[str, frozenset[str]] = {
    "schema_migrations": frozenset({"version", "name", "applied_at"}),
    "settings": frozenset({"key", "value", "updated_at"}),
    "model_profiles": frozenset(
        {
            "profile_id",
            "name",
            "provider",
            "protocol",
            "base_url",
            "model",
            "api_key_ref",
            "api_key_hint",
            "capabilities",
            "request_options",
            "test_status",
            "test_detail",
            "enabled",
            "deletion_pending",
            "deletion_error",
            "created_at",
            "updated_at",
        }
    ),
    "projects": frozenset(
        {
            "project_id",
            "name",
            "root_path",
            "root_path_key",
            "status",
            "default_model_profile_id",
            "created_at",
            "updated_at",
            "archived_at",
        }
    ),
    "threads": frozenset(
        {
            "thread_id",
            "project_id",
            "title",
            "first_prompt",
            "model_profile_id",
            "latest_run_id",
            "latest_run_status",
            "deletion_pending",
            "deletion_error",
            "created_at",
            "updated_at",
        }
    ),
    "runs": frozenset(
        {
            "run_id",
            "project_id",
            "thread_id",
            "parent_run_id",
            "client_request_id",
            "status",
            "task_kind",
            "permission_mode",
            "prompt",
            "model_profile_id",
            "model_snapshot",
            "queued_reason",
            "error",
            "last_seq",
            "created_at",
            "started_at",
            "finished_at",
            "updated_at",
        }
    ),
    "run_events": frozenset(
        {
            "event_id",
            "project_id",
            "thread_id",
            "run_id",
            "step_id",
            "seq",
            "kind",
            "status",
            "title",
            "payload",
            "truncated",
            "created_at",
            "updated_at",
        }
    ),
    "thread_plans": frozenset(
        {
            "plan_id",
            "project_id",
            "thread_id",
            "run_id",
            "status",
            "prompt",
            "plan_text",
            "plan_path",
            "created_at",
        }
    ),
    "review_findings": frozenset(
        {
            "finding_id",
            "project_id",
            "thread_id",
            "run_id",
            "file",
            "line",
            "severity",
            "title",
            "description",
            "status",
            "created_at",
            "updated_at",
        }
    ),
    "change_sets": frozenset(
        {
            "change_set_id",
            "run_id",
            "project_id",
            "status",
            "baseline_kind",
            "baseline_json",
            "coverage_note",
            "created_at",
            "updated_at",
        }
    ),
    "change_set_files": frozenset(
        {
            "id",
            "change_set_id",
            "path",
            "change_type",
            "additions",
            "deletions",
            "content_kind",
            "before_path",
            "after_path",
            "skip_reason",
        }
    ),
    "project_permissions": frozenset({"id", "project_id", "path", "mode", "created_at"}),
}

REQUIRED_INDEXES: tuple[str, ...] = (
    "idx_projects_root_path_key",
    "idx_threads_project_updated",
    "idx_runs_client_request_id",
    "idx_runs_active_thread",
    "idx_change_sets_run",
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]) for row in rows}


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _index_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name IS NOT NULL"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _assert_equal(name: str, actual, expected) -> None:
    if actual != expected:
        raise AssertionError(f"{name}: expected {expected!r}, got {actual!r}")


def _verify_a1_schema() -> None:
    db_path = Path(tempfile.mkdtemp(prefix="arh-schema-a1-")) / "store.sqlite"
    version = apply_business_migrations(db_path)
    _assert_equal("schema version after init", version, 1)
    _assert_equal("schema version reread", get_schema_version(db_path), 1)
    _assert_equal("idempotent init", apply_business_migrations(db_path), 1)

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        tables = _table_names(conn)
        if "schema_migrations" not in tables:
            raise AssertionError("schema_migrations missing")
        missing = [name for name in BUSINESS_TABLES if name not in tables]
        if missing:
            raise AssertionError(f"missing tables: {missing}")
        leaked = [name for name in FORBIDDEN_TABLES if name in tables]
        if leaked:
            raise AssertionError(f"forbidden tables present: {leaked}")

        for table, expected in EXPECTED_COLUMNS.items():
            actual = frozenset(_column_names(conn, table))
            if actual != expected:
                raise AssertionError(
                    f"{table} columns mismatch extra={sorted(actual - expected)} "
                    f"missing={sorted(expected - actual)}"
                )

        leaked_cols = [name for name in FORBIDDEN_THREAD_COLUMNS if name in _column_names(conn, "threads")]
        if leaked_cols:
            raise AssertionError(f"threads still has teaching columns: {leaked_cols}")

        indexes = _index_names(conn)
        missing_indexes = [name for name in REQUIRED_INDEXES if name not in indexes]
        if missing_indexes:
            raise AssertionError(f"missing indexes: {missing_indexes}")

        active_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='idx_runs_active_thread'"
        ).fetchone()
        if active_sql is None or "queued" not in str(active_sql[0]):
            raise AssertionError(f"active-run partial unique index missing predicate: {active_sql}")

        fk_projects = {
            (row[2], row[3], row[4])
            for row in conn.execute("PRAGMA foreign_key_list(projects)").fetchall()
        }
        if ("model_profiles", "default_model_profile_id", "profile_id") not in fk_projects:
            raise AssertionError(f"projects FK to model_profiles missing: {fk_projects}")

        try:
            conn.execute(
                """
                INSERT INTO projects (
                  project_id, name, root_path, root_path_key, status,
                  default_model_profile_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "p1",
                    "demo",
                    r"C:\work\demo",
                    r"c:\work\demo",
                    "active",
                    "missing-profile",
                    "2026-01-01T00:00:00+00:00",
                    "2026-01-01T00:00:00+00:00",
                ),
            )
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("foreign keys were not enforced for projects.default_model_profile_id")
    finally:
        conn.close()

    store = LocalSqliteStore(db_path)
    try:
        fk = store._conn.execute("PRAGMA foreign_keys").fetchone()
        if fk is None or int(fk[0]) != 1:
            raise AssertionError(f"LocalSqliteStore must enable foreign_keys, got {fk}")
        if store.has_legacy_threads_table():
            raise AssertionError("new schema must not be treated as a legacy teaching store")
    finally:
        store.close()

    legacy = Path(tempfile.mkdtemp(prefix="arh-schema-legacy-")) / "store.sqlite"
    legacy_conn = sqlite3.connect(str(legacy))
    try:
        legacy_conn.execute("CREATE TABLE threads (thread_id TEXT, repo_url TEXT)")
        legacy_conn.commit()
    finally:
        legacy_conn.close()
    try:
        apply_business_migrations(legacy)
    except LegacyTeachingStoreError:
        pass
    else:
        raise AssertionError("legacy teaching store must be rejected")
    if get_schema_version(legacy) != 0:
        raise AssertionError("legacy store must not receive schema_migrations")


def _expect_conflict(code: str, fn) -> StoreConflictError:
    try:
        fn()
    except StoreConflictError as exc:
        if exc.code != code:
            raise AssertionError(f"expected conflict {code}, got {exc.code}: {exc}") from exc
        return exc
    raise AssertionError(f"expected StoreConflictError {code}")


def _expect_validation(code: str, fn) -> StoreValidationError:
    try:
        fn()
    except StoreValidationError as exc:
        if exc.code != code:
            raise AssertionError(f"expected validation {code}, got {exc.code}: {exc}") from exc
        return exc
    raise AssertionError(f"expected StoreValidationError {code}")


def _usable_profile(store: LocalSqliteStore, profile_id: str = "profile-main") -> dict:
    store.create_model_profile(
        name="Main",
        provider="openai",
        model="gpt-5",
        profile_id=profile_id,
    )
    current = store.get_model_profile(profile_id)
    assert current is not None
    return store.write_model_profile_test_result(
        profile_id,
        expected_updated_at=current["updated_at"],
        test_status="passed",
        test_detail={"text": {"ok": True}, "streaming": {"ok": True}, "tools": {"ok": True}},
        capabilities={"text": True, "streaming": True, "tools": True},
    )


def _snapshot(profile: dict) -> dict:
    return {
        "profile_id": profile["profile_id"],
        "name": profile["name"],
        "provider": profile["provider"],
        "protocol": profile["protocol"],
        "base_url": profile["base_url"],
        "model": profile["model"],
        "capabilities": profile["capabilities"],
        "request_options": profile["request_options"],
    }


def _verify_a2_config_store() -> None:
    db_path = Path(tempfile.mkdtemp(prefix="arh-schema-a2-")) / "store.sqlite"
    store = LocalSqliteStore(db_path)
    try:
        _assert_equal("default model unset", store.get_default_model_profile_id(), None)

        try:
            store.set_setting("api_key", "sk-live-secret-value-123456")
        except StoreValidationError:
            pass
        else:
            raise AssertionError("settings must reject secret keys")

        profile = store.create_model_profile(
            name="OpenAI",
            provider="openai",
            model="gpt-5",
            profile_id="profile-openai",
        )
        _assert_equal("openai default base_url", profile["base_url"], OPENAI_DEFAULT_BASE_URL)
        _assert_equal("new profile untested", profile["test_status"], "untested")
        _assert_equal("new profile no key", profile["has_api_key"], False)
        if profile["capabilities"]["tools"] or profile["capabilities"]["text"]:
            raise AssertionError("new profile capabilities must start false")

        try:
            store.create_model_profile(
                name="secret-profile",
                provider="custom",
                model="x",
                base_url="https://api.example.com/v1",
                api_key_ref="sk-live-secret-value-123456",
            )
        except StoreValidationError:
            pass
        else:
            raise AssertionError("api_key_ref must not accept a raw key")

        custom = store.create_model_profile(
            name="Compatible",
            provider="custom",
            model="deepseek-v4-pro",
            base_url="https://api.example.com/v1",
            request_options={"temperature": 0.2, "max_tokens": 1024},
            api_key_ref="ARH/model-profile/profile-custom",
            api_key_hint="sk-...abcd",
            profile_id="profile-custom",
        )
        _assert_equal("custom has_api_key", custom["has_api_key"], True)
        copied = store.copy_model_profile("profile-custom")
        if copied["profile_id"] == "profile-custom":
            raise AssertionError("copy must allocate a new profile_id")
        _assert_equal("copy has no key", copied["has_api_key"], False)
        _assert_equal("copy ref", copied["api_key_ref"], None)
        _assert_equal("copy hint", copied["api_key_hint"], None)
        _assert_equal("copy request_options", copied["request_options"]["max_tokens"], 1024)

        renamed = store.update_model_profile("profile-custom", name="Compatible 2")
        _assert_equal("rename keeps test_status", renamed["test_status"], "untested")
        store.write_model_profile_test_result(
            "profile-custom",
            expected_updated_at=renamed["updated_at"],
            test_status="passed",
            test_detail={"text": {"ok": True}, "streaming": {"ok": True}, "tools": {"ok": True}},
            capabilities={"text": True, "streaming": True, "tools": True},
        )
        passed = store.get_model_profile("profile-custom")
        assert passed is not None
        _assert_equal("test write", passed["test_status"], "passed")
        stale = _expect_conflict(
            "invalid_request",
            lambda: store.write_model_profile_test_result(
                "profile-custom",
                expected_updated_at=renamed["updated_at"],
                test_status="passed",
                test_detail={"text": {"ok": True}, "streaming": {"ok": True}, "tools": {"ok": True}},
                capabilities={"text": True, "streaming": True, "tools": True},
            ),
        )
        del stale
        reset = store.update_model_profile("profile-custom", model="deepseek-v4-flash")
        _assert_equal("model change resets test", reset["test_status"], "untested")
        _assert_equal("model change clears tools", reset["capabilities"]["tools"], False)

        cleared = store.update_model_profile("profile-custom", api_key_ref=None, api_key_hint=None)
        _assert_equal("clear credential", cleared["has_api_key"], False)

        store.set_default_model_profile_id("profile-openai")
        _assert_equal("global default", store.get_default_model_profile_id(), "profile-openai")

        project = store.insert_project(
            name="demo",
            root_path=r"C:\work\demo",
            root_path_key=r"c:\work\demo",
            project_id="project-demo",
            default_model_profile_id="profile-openai",
        )
        _assert_equal("project default", project["default_model_profile_id"], "profile-openai")
        _assert_equal("project status", project["status"], "active")

        duplicate = _expect_conflict(
            "project_path_duplicate",
            lambda: store.insert_project(
                name="demo2",
                root_path=r"C:\work\demo",
                root_path_key=r"c:\work\demo",
            ),
        )
        _assert_equal("duplicate id", duplicate.details.get("project_id"), "project-demo")

        archived_first = store.insert_project(
            name="old",
            root_path=r"D:\old",
            root_path_key=r"d:\old",
            project_id="project-old",
        )
        store.archive_project("project-old")
        archived_dup = _expect_conflict(
            "project_path_duplicate",
            lambda: store.insert_project(
                name="old-again",
                root_path=r"D:\old",
                root_path_key=r"d:\old",
            ),
        )
        _assert_equal("archived duplicate status", archived_dup.details.get("status"), "archived")
        del archived_first

        renamed_project = store.update_project("project-demo", name="demo-renamed")
        _assert_equal("rename keeps path", renamed_project["root_path"], r"C:\work\demo")
        _assert_equal("rename name", renamed_project["name"], "demo-renamed")

        relinked = store.relink_project(
            "project-demo",
            root_path=r"E:\moved\demo",
            root_path_key=r"e:\moved\demo",
        )
        _assert_equal("relink id", relinked["project_id"], "project-demo")
        _assert_equal("relink path", relinked["root_path"], r"E:\moved\demo")

        store.archive_project("project-demo")
        archived = store.get_project("project-demo")
        assert archived is not None
        _assert_equal("archived status", archived["status"], "archived")
        if not archived["archived_at"]:
            raise AssertionError("archived_at must be set")
        _assert_equal("active list empty", [item["project_id"] for item in store.list_projects()], [])
        _assert_equal(
            "archived list",
            sorted(item["project_id"] for item in store.list_projects(status="archived")),
            ["project-demo", "project-old"],
        )
        restored = store.restore_project("project-demo")
        _assert_equal("restored", restored["status"], "active")
        _assert_equal("restored archived_at", restored["archived_at"], None)

        refs = _expect_conflict("model_in_use", lambda: store.begin_delete_model_profile("profile-openai"))
        if "project-demo" not in refs.details.get("project_ids", []):
            raise AssertionError(f"delete must list project refs: {refs.details}")
        if not refs.details.get("global_default"):
            raise AssertionError("delete must list global default ref")

        store.update_project("project-demo", default_model_profile_id=None)
        store.set_default_model_profile_id(None)
        pending = store.begin_delete_model_profile("profile-openai")
        _assert_equal("deletion pending", pending["deletion_pending"], True)
        try:
            store.update_model_profile("profile-openai", name="nope")
        except StoreConflictError as exc:
            _assert_equal("pending edit", exc.code, "deletion_pending")
        else:
            raise AssertionError("pending profile must not be editable")
        _assert_equal("finalize delete", store.finalize_delete_model_profile("profile-openai"), True)
        _assert_equal("deleted missing", store.get_model_profile("profile-openai"), None)
        after_delete = store.get_project("project-demo")
        assert after_delete is not None
        _assert_equal("project default cleared", after_delete["default_model_profile_id"], None)

        fk_profile = store.create_model_profile(
            name="fk",
            provider="openai",
            model="gpt-5",
            profile_id="profile-fk",
        )
        fk_project = store.insert_project(
            name="fk-project",
            root_path=r"C:\fk",
            root_path_key=r"c:\fk",
            project_id="project-fk",
            default_model_profile_id="profile-fk",
        )
        del fk_profile, fk_project
        store._conn.execute(
            "UPDATE model_profiles SET deletion_pending=1 WHERE profile_id=?",
            ("profile-fk",),
        )
        store._conn.commit()
        store.finalize_delete_model_profile("profile-fk")
        fk_after = store.get_project("project-fk")
        assert fk_after is not None
        _assert_equal("fk set null", fk_after["default_model_profile_id"], None)

        now = utc_now()
        store._conn.execute(
            """
            INSERT INTO threads (
              thread_id, project_id, title, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            """,
            ("thread-busy", "project-demo", "busy", now, now),
        )
        store._conn.execute(
            """
            INSERT INTO runs (
              run_id, project_id, thread_id, client_request_id, status,
              task_kind, permission_mode, prompt, model_snapshot, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 'running', 'coding', 'write', 'x', '{}', ?, ?)
            """,
            ("run-busy", "project-demo", "thread-busy", "client-busy", now, now),
        )
        store._conn.commit()
        _expect_conflict("project_busy", lambda: store.archive_project("project-demo"))
        _expect_conflict(
            "project_busy",
            lambda: store.relink_project(
                "project-demo",
                root_path=r"F:\x",
                root_path_key=r"f:\x",
            ),
        )

        store._conn.execute(
            """
            INSERT INTO project_permissions (id, project_id, path, mode, created_at)
            VALUES (?, ?, ?, 'read', ?)
            """,
            ("perm-1", "project-demo", r"C:\outside", now),
        )
        store._conn.commit()
        _assert_equal("permissions always empty", store.list_project_permissions("project-demo"), [])
        try:
            store.list_project_permissions("missing-project")
        except StoreNotFoundError:
            pass
        else:
            raise AssertionError("permissions lookup must require an existing project")

        raw = db_path.read_bytes()
        if b"sk-live-secret-value-123456" in raw:
            raise AssertionError("business store contained a raw API key")
    finally:
        store.close()


def _verify_a3_thread_run_store() -> None:
    db_path = Path(tempfile.mkdtemp(prefix="arh-schema-a3-")) / "store.sqlite"
    store = LocalSqliteStore(db_path)
    try:
        _assert_equal("empty store has no threads", store.list_threads(project_id="missing"), [])
        _assert_equal("qa is read", permission_mode_for_task_kind("qa"), "read")
        _assert_equal("coding is write", permission_mode_for_task_kind("coding"), "write")

        profile = _usable_profile(store)
        snapshot = _snapshot(profile)
        store.insert_project(
            name="demo",
            root_path=r"C:\work\demo",
            root_path_key=r"c:\work\demo",
            project_id="project-demo",
        )
        store.insert_project(
            name="other",
            root_path=r"C:\work\other",
            root_path_key=r"c:\work\other",
            project_id="project-other",
        )

        _expect_validation(
            "empty_content",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="   ",
                client_request_id="req-empty",
                task_kind="qa",
                model_snapshot=snapshot,
            ),
        )
        _expect_conflict(
            "model_not_usable",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="hello",
                client_request_id="req-untested",
                task_kind="qa",
                model_snapshot=_snapshot(
                    store.create_model_profile(
                        name="raw",
                        provider="openai",
                        model="gpt-5",
                        profile_id="profile-untested",
                    )
                ),
            ),
        )
        _expect_validation(
            "invalid_request",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="hello",
                client_request_id="req-secret",
                task_kind="qa",
                model_snapshot={**snapshot, "api_key": "sk-live-secret-value-123456"},
            ),
        )

        first = store.accept_run(
            project_id="project-demo",
            prompt="给登录接口补测试",
            client_request_id="req-1",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-demo",
            run_id="run-1",
        )
        _assert_equal("created thread", first["created_thread"], True)
        _assert_equal("thread project", first["thread"]["project_id"], "project-demo")
        _assert_equal("thread title", first["thread"]["title"], "给登录接口补测试")
        _assert_equal("first prompt stored", first["thread"]["first_prompt"], "给登录接口补测试")
        _assert_equal("run status", first["run"]["status"], "running")
        _assert_equal("permission write", first["run"]["permission_mode"], "write")
        _assert_equal("last_seq", first["run"]["last_seq"], 3)
        _assert_equal("latest run", first["thread"]["latest_run_id"], "run-1")
        if not first["run"]["started_at"]:
            raise AssertionError("running accept must set started_at")

        _expect_conflict(
            "thread_busy",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="再来一轮",
                client_request_id="req-2",
                task_kind="qa",
                model_snapshot=snapshot,
                thread_id="thread-demo",
            ),
        )
        _expect_conflict(
            "thread_busy",
            lambda: store.update_thread_model_profile("thread-demo", None),
        )

        replay = store.accept_run(
            project_id="project-demo",
            prompt="给登录接口补测试",
            client_request_id="req-1",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-demo",
        )
        _assert_equal("idempotent run", replay["run"]["run_id"], "run-1")
        _assert_equal("idempotent created_thread", replay["created_thread"], False)
        _expect_conflict(
            "idempotency_mismatch",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="另一段正文",
                client_request_id="req-1",
                task_kind="coding",
                model_snapshot=snapshot,
                thread_id="thread-demo",
            ),
        )

        ignored = store.accept_run(
            project_id="project-other",
            prompt="给登录接口补测试",
            client_request_id="req-1",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-demo",
        )
        _assert_equal("retry keeps original project", ignored["run"]["project_id"], "project-demo")

        store.update_run_status("run-1", "completed")
        completed = store.get_run("run-1")
        assert completed is not None
        _assert_equal("completed", completed["status"], "completed")
        if not completed["finished_at"]:
            raise AssertionError("terminal status must set finished_at")
        thread = store.get_thread("thread-demo")
        assert thread is not None
        _assert_equal("thread status synced", thread["latest_run_status"], "completed")
        _expect_validation(
            "invalid_request",
            lambda: store.update_run_status("run-1", "running"),
        )

        second = store.accept_run(
            project_id="project-other",
            prompt="第二轮只读问题",
            client_request_id="req-3",
            task_kind="qa",
            model_snapshot=snapshot,
            thread_id="thread-demo",
            run_id="run-2",
            status="queued",
            queued_reason="等待只读任务结束",
        )
        _assert_equal("second not create thread", second["created_thread"], False)
        _assert_equal("ignored other project", second["run"]["project_id"], "project-demo")
        _assert_equal("qa read", second["run"]["permission_mode"], "read")
        _assert_equal("queued", second["run"]["status"], "queued")
        _assert_equal("queued reason", second["run"]["queued_reason"], "等待只读任务结束")
        _assert_equal("queued started_at", second["run"]["started_at"], None)

        store.update_run_status("run-2", "running")
        store.update_run_status("run-2", "failed", error="模型超时")
        _expect_conflict(
            "continue_not_latest",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="从更早的运行继续",
                client_request_id="req-continue-old",
                task_kind="coding",
                model_snapshot=snapshot,
                thread_id="thread-demo",
                parent_run_id="run-1",
            ),
        )
        continued = store.accept_run(
            project_id="project-demo",
            prompt="从上次失败的地方继续",
            client_request_id="req-continue",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-demo",
            run_id="run-3",
            parent_run_id="run-2",
        )
        _assert_equal("parent kept", continued["run"]["parent_run_id"], "run-2")
        parent = store.get_run("run-2")
        assert parent is not None
        _assert_equal("parent status unchanged", parent["status"], "failed")

        store.update_run_status("run-3", "completed")
        other = store.accept_run(
            project_id="project-other",
            prompt="另一个项目的问题",
            client_request_id="req-other",
            task_kind="analysis",
            model_snapshot=snapshot,
        )
        _assert_equal("other project", other["thread"]["project_id"], "project-other")
        demo_ids = [item["thread_id"] for item in store.list_threads(project_id="project-demo")]
        other_ids = [item["thread_id"] for item in store.list_threads(project_id="project-other")]
        _assert_equal("demo threads", demo_ids, ["thread-demo"])
        if other["thread"]["thread_id"] not in other_ids:
            raise AssertionError(f"other project thread missing: {other_ids}")
        if "thread-demo" in other_ids:
            raise AssertionError("threads leaked across projects")

        store.update_run_status(other["run"]["run_id"], "completed")
        store.archive_project("project-other")
        _expect_conflict(
            "project_archived",
            lambda: store.accept_run(
                project_id="project-other",
                prompt="归档后不能跑",
                client_request_id="req-archived",
                task_kind="qa",
                model_snapshot=snapshot,
                thread_id=other["thread"]["thread_id"],
            ),
        )

        pending = store.begin_delete_thread("thread-demo")
        _assert_equal("thread pending", pending["deletion_pending"], True)
        _expect_conflict(
            "deletion_pending",
            lambda: store.accept_run(
                project_id="project-demo",
                prompt="删除中不能跑",
                client_request_id="req-deleted",
                task_kind="qa",
                model_snapshot=snapshot,
                thread_id="thread-demo",
            ),
        )

        raw = db_path.read_bytes()
        if b"sk-live-secret-value-123456" in raw:
            raise AssertionError("business store contained a raw API key")
        thread = store.get_thread("thread-demo")
        assert thread is not None
        if "repo_url" in thread or "pr_url" in thread:
            raise AssertionError(f"thread row still has teaching fields: {sorted(thread)}")
    finally:
        store.close()


def _verify_a4_run_events() -> None:
    db_path = Path(tempfile.mkdtemp(prefix="arh-schema-a4-")) / "store.sqlite"
    store = LocalSqliteStore(db_path)
    try:
        profile = _usable_profile(store, "profile-events")
        snapshot = _snapshot(profile)
        store.insert_project(
            name="demo",
            root_path=r"C:\work\events",
            root_path_key=r"c:\work\events",
            project_id="project-events",
        )
        notified: list[dict] = []
        store.add_event_listener(notified.append)

        accepted = store.accept_run(
            project_id="project-events",
            prompt="写一个测试",
            client_request_id="req-events-1",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-events",
            run_id="run-events",
        )
        _assert_equal("accept last_seq", accepted["run"]["last_seq"], 3)
        kinds = [event["kind"] for event in accepted["events"]]
        _assert_equal("accept kinds", kinds, ["run_accepted", "user_message", "run_status"])
        _assert_equal("accept seqs", [event["seq"] for event in accepted["events"]], [1, 2, 3])
        _assert_equal("notified accept", len(notified), 3)
        user = accepted["events"][1]
        _assert_equal("user index", user["message_index"], 0)
        _assert_equal("user complete", user["complete"], True)
        _assert_equal("user mode", user["mode"], "replace")

        _expect_validation(
            "invalid_request",
            lambda: store.accept_run(
                project_id="project-events",
                prompt="x" * (MESSAGE_BODY_MAX_BYTES + 1),
                client_request_id="req-too-long",
                task_kind="qa",
                model_snapshot=snapshot,
            ),
        )

        message_id = "msg-agent-1"
        start = store.upsert_run_event(
            "run-events",
            step_id=message_step_id(message_id),
            kind="message_start",
            payload={
                "message_id": message_id,
                "message_index": 1,
                "author": "agent",
                "content": "",
                "complete": False,
            },
        )
        created_at = start["created_at"]
        event_id_start = start["event_id"]
        delta = store.upsert_run_event(
            "run-events",
            step_id=message_step_id(message_id),
            kind="text_delta",
            payload={"content": "hello world", "complete": True},
        )
        _assert_equal("message created_at stable", delta["created_at"], created_at)
        if delta["event_id"] == event_id_start:
            raise AssertionError("updating a step must allocate a new event_id")
        _assert_equal("replace content", delta["content"], "hello world")
        _assert_equal("message complete", delta["complete"], True)
        _assert_equal("message index stable", delta["message_index"], 1)

        snapshot = store.get_run_event_snapshot("run-events", after_seq=0)
        message_steps = [event for event in snapshot["events"] if event["step_id"] == message_step_id(message_id)]
        _assert_equal("one cumulative message row", len(message_steps), 1)
        _assert_equal("cursor is last_seq", snapshot["cursor"], store.get_run("run-events")["last_seq"])
        _assert_equal("live while running", snapshot["live"], True)

        after = store.get_run_event_snapshot("run-events", after_seq=3)
        if any(event["seq"] <= 3 for event in after["events"]):
            raise AssertionError(f"after_seq must be exclusive: {after['events']}")
        empty = store.get_run_event_snapshot("run-events", after_seq=snapshot["cursor"])
        _assert_equal("no new events", empty["events"], [])
        _expect_validation(
            "invalid_request",
            lambda: store.get_run_event_snapshot("run-events", after_seq=snapshot["cursor"] + 1),
        )

        tool = store.upsert_run_event(
            "run-events",
            step_id=tool_step_id("call-1"),
            kind="tool_start",
            payload={"name": "execute", "input": "pytest", "output": ""},
            status="running",
            title="运行测试",
        )
        ended = store.upsert_run_event(
            "run-events",
            step_id=tool_step_id("call-1"),
            kind="tool_end",
            payload={"output": "ok", "exit_code": 0},
            status="completed",
        )
        _assert_equal("tool keeps input", ended["input"], "pytest")
        _assert_equal("tool name kept", ended["name"], "execute")
        _assert_equal("tool exit", ended["exit_code"], 0)
        _assert_equal("tool created_at stable", ended["created_at"], tool["created_at"])

        huge = store.upsert_run_event(
            "run-events",
            step_id=tool_step_id("call-big"),
            kind="tool_end",
            payload={"name": "execute", "input": "cat", "output": "n" * 80_000},
            status="completed",
        )
        if not huge["truncated"] or len(huge["output"]) >= 80_000:
            raise AssertionError("tool output must be truncated and marked")

        store.update_run_status("run-events", "completed")
        terminal = store.get_run_event_snapshot("run-events", after_seq=0)
        kinds_all = [event["kind"] for event in terminal["events"]]
        if "run_terminal" not in kinds_all:
            raise AssertionError(f"terminal event missing: {kinds_all}")
        _assert_equal("live after complete", terminal["live"], False)
        messages = store.list_thread_messages("thread-events")
        authors = [item["author"] for item in messages]
        _assert_equal("thread messages", authors, ["user", "agent"])

        failed: list[dict] = []
        store.add_event_listener(failed.append)
        before = len(failed)
        try:
            store.upsert_run_event(
                "missing-run",
                step_id="run",
                kind="run_status",
                payload={"status": "failed"},
            )
        except StoreNotFoundError:
            pass
        else:
            raise AssertionError("missing run must fail persistence")
        _assert_equal("failed write does not notify", len(failed), before)
    finally:
        store.close()


def _verify_a5_artifacts_repair_and_deletion() -> None:
    from agent.core.startup_repair import (
        StartupCleanupError,
        contained_resource_dir,
        delete_checkpoint_threads,
        delete_pending_thread,
        repair_open_business_state,
    )
    from agent.store.artifact_access import CHANGE_SET_MAX_FILES
    from agent.store.event_access import message_step_id, tool_step_id
    from agent.store.run_access import INTERRUPTED_QUEUED_NOTE, INTERRUPTED_RUN_NOTE

    db_path = Path(tempfile.mkdtemp(prefix="arh-schema-a5-")) / "store.sqlite"
    data_dir = Path(tempfile.mkdtemp(prefix="arh-schema-a5-data-"))
    store = LocalSqliteStore(db_path)
    try:
        profile = _usable_profile(store, "profile-a5")
        snapshot = _snapshot(profile)
        store.insert_project(
            name="demo",
            root_path=r"C:\work\a5",
            root_path_key=r"c:\work\a5",
            project_id="project-a5",
        )
        running = store.accept_run(
            project_id="project-a5",
            prompt="正在改登录",
            client_request_id="req-a5-running",
            task_kind="coding",
            model_snapshot=snapshot,
            thread_id="thread-running",
            run_id="run-running",
        )
        agent_message = store.upsert_run_event(
            "run-running",
            step_id=message_step_id("msg-partial"),
            kind="message_start",
            payload={
                "message_id": "msg-partial",
                "message_index": 1,
                "author": "agent",
                "content": "写到一半",
                "complete": False,
            },
        )
        store.upsert_run_event(
            "run-running",
            step_id=tool_step_id("call-open"),
            kind="tool_start",
            payload={"name": "execute", "input": "pytest", "output": "running"},
            status="running",
            title="运行测试",
        )
        queued = store.accept_run(
            project_id="project-a5",
            prompt="等一下再看",
            client_request_id="req-a5-queued",
            task_kind="qa",
            model_snapshot=snapshot,
            thread_id="thread-queued",
            run_id="run-queued",
            status="queued",
            queued_reason="等待写任务",
        )
        _assert_equal("queued before repair", queued["run"]["status"], "queued")
        seq_before = store.get_run("run-running")["last_seq"]
        interrupted = store.interrupt_leftover_runs()
        _assert_equal("interrupted ids", sorted(interrupted), ["run-queued", "run-running"])
        running_after = store.get_run("run-running")
        queued_after = store.get_run("run-queued")
        assert running_after is not None and queued_after is not None
        _assert_equal("running became interrupted", running_after["status"], "interrupted")
        _assert_equal("running note", running_after["error"], INTERRUPTED_RUN_NOTE)
        _assert_equal("queued became interrupted", queued_after["status"], "interrupted")
        _assert_equal("queued note", queued_after["error"], INTERRUPTED_QUEUED_NOTE)
        _assert_equal("queued never started", queued_after["started_at"], None)
        thread = store.get_thread("thread-running")
        assert thread is not None
        _assert_equal("thread synced", thread["latest_run_status"], "interrupted")
        partial = store.get_run_event_snapshot("run-running", after_seq=0)
        messages = [event for event in partial["events"] if event["step_id"] == message_step_id("msg-partial")]
        _assert_equal("partial message kept", len(messages), 1)
        _assert_equal("partial stays incomplete", messages[0]["complete"], False)
        _assert_equal("partial text kept", messages[0]["content"], "写到一半")
        _assert_equal("partial created_at kept", messages[0]["created_at"], agent_message["created_at"])
        tools = [event for event in partial["events"] if event["step_id"] == tool_step_id("call-open")]
        _assert_equal("one tool row", len(tools), 1)
        _assert_equal("tool failed", tools[0]["status"], "failed")
        _assert_equal("tool input kept", tools[0]["input"], "pytest")
        if INTERRUPTED_RUN_NOTE not in str(tools[0]["output"]):
            raise AssertionError(f"tool note missing: {tools[0]['output']}")
        if store.get_run("run-running")["last_seq"] <= seq_before:
            raise AssertionError("interrupt must allocate new event seq")
        seq_after = store.get_run("run-running")["last_seq"]
        _assert_equal("second interrupt is idle", store.interrupt_leftover_runs(), [])
        _assert_equal("seq stable", store.get_run("run-running")["last_seq"], seq_after)
        _assert_equal("no active run", store.get_active_run("thread-running"), None)

        first_plan = store.save_thread_plan(
            thread_id="thread-running",
            run_id="run-running",
            prompt="先给方案",
            plan_text="第一步",
            plan_id="plan-old",
            plan_path="plans/thread-running/old.md",
        )
        second_plan = store.save_thread_plan(
            thread_id="thread-running",
            run_id="run-running",
            prompt="再给方案",
            plan_text="第二步",
            plan_id="plan-new",
        )
        _assert_equal("new plan ready", second_plan["status"], "ready")
        saved_old = [item for item in store.list_thread_plans("thread-running") if item["plan_id"] == "plan-old"]
        _assert_equal("old plan superseded", saved_old[0]["status"], "superseded")
        latest_ready = store.get_latest_thread_plan("thread-running", status="ready")
        assert latest_ready is not None
        _assert_equal("latest ready", latest_ready["plan_id"], "plan-new")
        _assert_equal("plan project", first_plan["project_id"], "project-a5")
        _expect_validation(
            "invalid_request",
            lambda: store.save_thread_plan(
                thread_id="thread-running",
                run_id="run-running",
                prompt="坏路径",
                plan_text="x",
                plan_path="../secret.md",
            ),
        )

        finding = store.add_review_finding(
            finding_id="finding-1",
            project_id="project-a5",
            thread_id="thread-running",
            run_id="run-running",
            file="src/login.py",
            line=12,
            severity="error",
            title="缺少校验",
            description="空密码也能登录",
        )
        _assert_equal("finding id", finding["finding_id"], "finding-1")
        _assert_equal("finding run", finding["run_id"], "run-running")
        listed = store.list_findings("thread-running")
        _assert_equal("finding list", [item["finding_id"] for item in listed], ["finding-1"])
        _expect_validation(
            "invalid_request",
            lambda: store.add_review_finding(
                finding_id="finding-bad",
                project_id="project-a5",
                thread_id="thread-running",
                run_id="run-running",
                file=r"C:\secret.py",
                line=1,
                severity="info",
                title="绝对路径",
                description="不应该写入",
            ),
        )

        pending_change = store.save_change_set(
            run_id="run-running",
            change_set_id="change-1",
            status="pending",
            baseline_kind="git",
            baseline={"head": "abc"},
            files=[],
        )
        ready_change = store.save_change_set(
            run_id="run-running",
            status="ready",
            baseline_kind="git",
            files=[
                {
                    "path": "src/login.py",
                    "change_type": "modified",
                    "content_kind": "text",
                    "additions": 2,
                    "deletions": 1,
                    "before_path": "changes/run-running/src/login.py.before",
                    "after_path": "changes/run-running/src/login.py.after",
                }
            ],
        )
        _assert_equal("change id stable", ready_change["change_set_id"], pending_change["change_set_id"])
        _assert_equal("baseline kept", ready_change["baseline"]["head"], "abc")
        _assert_equal("one file", [item["path"] for item in ready_change["files"]], ["src/login.py"])
        _expect_validation(
            "invalid_request",
            lambda: store.save_change_set(
                run_id="run-running",
                status="ready",
                baseline_kind="files",
                files=[
                    {
                        "path": "../outside.txt",
                        "change_type": "added",
                        "content_kind": "text",
                    }
                ],
            ),
        )
        too_many = [
            {"path": f"f{index}.txt", "change_type": "added", "content_kind": "skipped", "skip_reason": "limit"}
            for index in range(CHANGE_SET_MAX_FILES + 1)
        ]
        _expect_validation(
            "invalid_request",
            lambda: store.save_change_set(
                run_id="run-running",
                status="ready",
                baseline_kind="files",
                files=too_many,
            ),
        )

        pending_profile = store.create_model_profile(
            name="pending-delete",
            provider="openai",
            model="gpt-5",
            profile_id="profile-delete",
        )
        del pending_profile
        store.begin_delete_model_profile("profile-delete")
        recorded = store.record_model_profile_deletion_error(
            "profile-delete",
            "cleanup failed sk-live-secret-value-123456",
        )
        _assert_equal("profile still pending", recorded["deletion_pending"], True)
        if "sk-live-secret-value-123456" in (recorded["deletion_error"] or ""):
            raise AssertionError("deletion_error kept a raw key")
        if "sk-...redacted" not in (recorded["deletion_error"] or ""):
            raise AssertionError(f"deletion_error was not redacted: {recorded['deletion_error']}")
        _expect_validation(
            "invalid_request",
            lambda: store.record_model_profile_deletion_error("profile-a5", "nope"),
        )

        store.begin_delete_thread("thread-running")
        errored = store.record_thread_deletion_error("thread-running", "disk busy")
        _assert_equal("thread error kept", errored["deletion_error"], "disk busy")
        _assert_equal("thread still pending", store.get_thread("thread-running")["deletion_pending"], True)

        (data_dir / "changes" / "run-running").mkdir(parents=True)
        (data_dir / "changes" / "run-running" / "note.txt").write_text("diff", encoding="utf-8")
        (data_dir / "plans" / "thread-running").mkdir(parents=True)
        (data_dir / "plans" / "thread-running" / "plan.md").write_text("plan", encoding="utf-8")
        (data_dir / "changes").mkdir(exist_ok=True)
        (data_dir / "changes" / "run-file").write_text("not a directory", encoding="utf-8")
        try:
            contained_resource_dir(data_dir / "changes", "run-file")
        except StartupCleanupError:
            pass
        else:
            raise AssertionError("a file must not be treated as a resource directory")
        try:
            contained_resource_dir(data_dir / "changes", "../escape")
        except StartupCleanupError:
            pass
        else:
            raise AssertionError("path escape must be rejected")

        calls: list[str] = []

        def fail_checkpoint(key: str) -> None:
            raise StartupCleanupError(f"checkpoint failed for {key}")

        _assert_equal(
            "cleanup failure keeps thread",
            delete_pending_thread(
                store,
                "thread-running",
                data_dir=data_dir,
                delete_checkpoint=fail_checkpoint,
            ),
            False,
        )
        failed_thread = store.get_thread("thread-running")
        assert failed_thread is not None
        _assert_equal("failure stays pending", failed_thread["deletion_pending"], True)
        if not failed_thread["deletion_error"]:
            raise AssertionError("cleanup failure must record deletion_error")

        def record_checkpoint(key: str) -> None:
            calls.append(key)

        _assert_equal(
            "cleanup retry deletes thread",
            delete_pending_thread(
                store,
                "thread-running",
                data_dir=data_dir,
                delete_checkpoint=record_checkpoint,
            ),
            True,
        )
        _assert_equal("thread removed", store.get_thread("thread-running"), None)
        _assert_equal("plans cascaded", store.list_thread_plans("thread-running"), [])
        _assert_equal("findings cascaded", store.list_review_findings("thread-running"), [])
        _assert_equal("change set cascaded", store.get_change_set_for_run("run-running"), None)
        _assert_equal("project kept", store.get_project("project-a5")["name"], "demo")
        if (data_dir / "changes" / "run-running").exists() or (data_dir / "plans" / "thread-running").exists():
            raise AssertionError("derived resource directories were not removed")
        if "run-running" not in calls or "thread-running" not in calls:
            raise AssertionError(f"checkpoint keys missing: {calls}")
        _assert_equal("second finalize", store.finalize_delete_thread("thread-running"), False)
        if (data_dir / "changes" / "run-file").read_text(encoding="utf-8") != "not a directory":
            raise AssertionError("unrelated file was removed")

        checkpoint_db = Path(tempfile.mkdtemp(prefix="arh-schema-a5-cp-")) / "checkpoints.sqlite"
        delete_checkpoint_threads(checkpoint_db, ["run-running"])

        kept = store.get_model_profile("profile-delete")
        assert kept is not None and kept["deletion_pending"]
        repair_open_business_state(store, data_dir=data_dir, checkpoint_db=checkpoint_db)
        _assert_equal("startup finishes pending profile deletion", store.get_model_profile("profile-delete"), None)
        _assert_equal("profile cleanup is idempotent", store.finalize_delete_model_profile("profile-delete"), False)

        raw = db_path.read_bytes()
        if b"sk-live-secret-value-123456" in raw:
            raise AssertionError("business store contained a raw API key")
        if b"approved_at" in raw:
            raise AssertionError("thread_plans still stored approved_at")
    finally:
        store.close()


def main() -> None:
    _verify_a1_schema()
    with tempfile.TemporaryDirectory(prefix="arh-migration-rollback-") as folder:
        database = Path(folder) / "store.sqlite"
        assert apply_business_migrations(database) == 1
        broken = Migration(2, "example", "CREATE TABLE example(value TEXT); INSERT INTO missing VALUES (1);")
        try:
            apply_business_migrations(database, (broken,))
        except sqlite3.OperationalError as exc:
            assert "missing" in str(exc)
        else:
            raise AssertionError("迁移应当失败")
        assert get_schema_version(database) == 1
        with sqlite3.connect(database) as connection:
            assert connection.execute("SELECT name FROM sqlite_master WHERE name='example'").fetchone() is None
        connection.close()
        corrected = Migration(2, "example", "CREATE TABLE example(value TEXT); INSERT INTO example VALUES ('a;b');")
        assert apply_business_migrations(database, (corrected,)) == 2
        assert apply_business_migrations(database, (corrected,)) == 2
    _verify_a2_config_store()
    _verify_a3_thread_run_store()
    _verify_a4_run_events()
    _verify_a5_artifacts_repair_and_deletion()
    print("store schema verification passed")


if __name__ == "__main__":
    main()
