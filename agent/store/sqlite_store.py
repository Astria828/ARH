from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

from agent.store.artifact_access import ArtifactAccessMixin
from agent.store.config_access import ConfigAccessMixin
from agent.store.event_access import EventAccessMixin
from agent.store.run_access import RunAccessMixin


class LocalSqliteStore(EventAccessMixin, RunAccessMixin, ConfigAccessMixin, ArtifactAccessMixin):
    """ARH 业务 SQLite Store。

    schema version 1。配置、项目、会话、运行、事件、方案、审查和变更集
    都走新访问函数。
    """

    def __init__(self, db_path: Path):
        # check_same_thread=False 允许 FastAPI 后台任务、SSE 读取和工具写事件跨线程访问。
        # 但 sqlite3 的同一个连接不能无锁并发提交，所以必须用 RLock 串行化所有数据库操作。
        self.db_path = db_path
        self._lock = threading.RLock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._configure_connection()
        self._legacy_threads = False
        self._init_schema()

    def _configure_connection(self) -> None:
        """配置 SQLite 连接，提升本地多线程读写稳定性。

        WAL 模式允许读写更好地并发；busy_timeout 可以让短时间锁等待自动重试，
        避免 Agent 正在写事件时前端 SSE 读取刚好撞上锁就失败。
        """

        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        """关闭 SQLite 连接，主要供独立验证脚本释放临时数据库文件。"""

        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        """通过顺序迁移初始化业务库。"""

        from agent.core.migrations import prepare_business_store

        with self._lock:
            prepare_business_store(self._conn, self.db_path)
            self._legacy_threads = self._has_column("threads", "repo_url")

    def _table_exists(self, name: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return row is not None

    def _has_column(self, table: str, column: str) -> bool:
        if not self._table_exists(table):
            return False
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(str(row["name"]) == column for row in rows)

    def has_legacy_threads_table(self) -> bool:
        return self._legacy_threads
