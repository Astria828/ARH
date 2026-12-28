from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


class LegacyTeachingStoreError(RuntimeError):
    """当前 SQLite 是旧教学库，不能在此文件上升级为 ARH schema。"""


BUSINESS_TABLES: tuple[str, ...] = (
    "settings",
    "model_profiles",
    "projects",
    "threads",
    "runs",
    "run_events",
    "thread_plans",
    "review_findings",
    "change_sets",
    "change_set_files",
    "project_permissions",
)

FORBIDDEN_TABLES: tuple[str, ...] = ("thread_messages",)

FORBIDDEN_THREAD_COLUMNS: tuple[str, ...] = (
    "repo_url",
    "repo_owner",
    "repo_name",
    "branch_name",
    "pr_url",
)


def _init_schema_sql() -> str:
    return files("agent.store").joinpath("schema.sql").read_text(encoding="utf-8")


MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "init", _init_schema_sql()),
)


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {str(row[0]) for row in rows}


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    if not rows:
        return set()
    # sqlite3.Row 或 tuple 都兼容。
    names: set[str] = set()
    for row in rows:
        try:
            names.add(str(row["name"]))
        except (KeyError, IndexError, TypeError):
            names.add(str(row[1]))
    return names


def is_legacy_teaching_store(conn: sqlite3.Connection) -> bool:
    """识别 LX-AICODING 教学库：无 schema_migrations，且 threads 含 repo_url。"""

    tables = _table_names(conn)
    if "schema_migrations" in tables:
        return False
    if "threads" in tables and "repo_url" in _column_names(conn, "threads"):
        return True
    if "threads" in tables and "projects" not in tables:
        return True
    return False


def ensure_schema_migrations_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
          version INTEGER PRIMARY KEY,
          name TEXT NOT NULL,
          applied_at TEXT NOT NULL
        )
        """
    )


def current_schema_version(conn: sqlite3.Connection) -> int:
    tables = _table_names(conn)
    if "schema_migrations" not in tables:
        return 0
    row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    if row is None:
        return 0
    return int(row[0] or 0)


def get_schema_version(db_path: Path) -> int:
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(str(db_path))
    try:
        return current_schema_version(conn)
    finally:
        conn.close()


def _apply_one(conn: sqlite3.Connection, migration: Migration) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version=?", (migration.version,)).fetchone() is None:
            # executescript commits an open transaction in sqlite3's default mode.
            # Keep statements and the version marker under the same lock and transaction.
            start = 0
            for index, character in enumerate(migration.sql):
                if character == ";":
                    statement = migration.sql[start:index + 1]
                    if sqlite3.complete_statement(statement):
                        conn.execute(statement)
                        start = index + 1
            tail = migration.sql[start:].strip()
            if tail:
                conn.execute(tail)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (migration.version, migration.name, datetime.now(UTC).isoformat()),
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def apply_migrations_on_connection(
    conn: sqlite3.Connection,
    db_path: Path | None,
    migrations: Iterable[Migration],
) -> None:
    if is_legacy_teaching_store(conn):
        location = str(db_path) if db_path is not None else "store.sqlite"
        raise LegacyTeachingStoreError(
            f"检测到旧教学数据库，未迁移；请改用新的 ARH 数据目录。当前文件：{location}"
        )
    conn.execute("PRAGMA foreign_keys=ON")
    ensure_schema_migrations_table(conn)
    applied = {
        int(row[0])
        for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
    }
    for migration in migrations:
        if migration.version in applied:
            continue
        _apply_one(conn, migration)
        applied.add(migration.version)


def prepare_business_store(conn: sqlite3.Connection, db_path: Path | None = None) -> None:
    """在已有连接上执行启动迁移。拒绝旧教学库。"""

    apply_migrations_on_connection(conn, db_path, MIGRATIONS)


def apply_business_migrations(db_path: Path, migrations: Iterable[Migration] | None = None) -> int:
    """打开业务库并应用未执行的顺序迁移。返回当前版本。"""

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        apply_migrations_on_connection(conn, db_path, tuple(migrations) if migrations is not None else MIGRATIONS)
        return current_schema_version(conn)
    finally:
        conn.close()
