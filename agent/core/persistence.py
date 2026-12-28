from __future__ import annotations

import sqlite3
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.store.sqlite import SqliteStore

from agent.core import settings
from agent.core.migrations import apply_business_migrations


def ensure_data_layout() -> None:
    """创建 ARH 用户数据目录布局。不创建用户项目目录。"""

    for path in (
        settings.ARH_DATA_DIR,
        settings.DATA_DIR,
        settings.LOG_DIR,
        settings.RUNTIME_DIR,
        settings.CACHE_DIR,
        settings.TEMP_DIR,
    ):
        path.mkdir(parents=True, exist_ok=True)


def run_startup_persistence() -> None:
    """取得单实例锁之后执行：建目录、迁移业务库、修复残留运行和未完成删除。"""

    if settings.HOST != "127.0.0.1":
        raise RuntimeError("ARH 只允许监听 127.0.0.1。")
    ensure_data_layout()
    from agent.core.process_registry import recover_command_jobs

    recover_command_jobs(settings.RUNTIME_DIR / "jobs")
    apply_business_migrations(settings.STORE_DB_PATH)
    _repair_business_state()


def _repair_business_state() -> None:
    from agent.core.startup_repair import repair_open_business_state
    from agent.store.sqlite_store import LocalSqliteStore

    store = LocalSqliteStore(settings.STORE_DB_PATH)
    try:
        repair_open_business_state(
            store,
            data_dir=settings.ARH_DATA_DIR,
            checkpoint_db=settings.CHECKPOINT_DB_PATH,
        )
    finally:
        store.close()


def store_is_writable() -> bool:
    try:
        ensure_data_layout()
        probe = settings.RUNTIME_DIR / ".write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        apply_business_migrations(settings.STORE_DB_PATH)
        return True
    except Exception:
        return False


def make_checkpointer(db_path: Path) -> SqliteSaver:
    """创建保存 LangGraph thread state 的 SQLite checkpointer。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver


def make_langgraph_store(db_path: Path) -> SqliteStore:
    """创建 DeepAgents StoreBackend 使用的 LangGraph SQLite Store。

    该数据库只负责 `/memories/...` 这类长期记忆文件的底层持久化。
    表结构、文件内容格式和读写协议都由 LangGraph Store 管理，项目代码只负责
    提供数据库路径和复用同一个 store 实例。
    """

    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
    store = SqliteStore(conn)
    store.setup()
    return store
