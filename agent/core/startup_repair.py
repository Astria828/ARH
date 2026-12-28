"""启动后修复业务库：中断残留运行，并重试未完成的会话删除。"""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from agent.store.config_access import redact_deletion_error
from agent.store.sqlite_store import LocalSqliteStore

logger = logging.getLogger("agent.startup")

RESOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
RUN_RESOURCE_DIRS = ("changes", "reviews", "temp", "artifacts")


class StartupCleanupError(RuntimeError):
    """派生清理路径不合法，或目标不是可删除的普通目录。"""


def contained_resource_dir(root: Path, name: str) -> Path | None:
    """返回 root 下的真实子目录。目标不存在视为该步已完成。"""

    if not RESOURCE_ID.fullmatch(name):
        raise StartupCleanupError("清理标识无效。")
    root_resolved = root.resolve()
    candidate = root_resolved / name
    if candidate.is_symlink() or candidate.is_junction():
        raise StartupCleanupError("拒绝清理符号链接。")
    if not candidate.exists():
        return None
    if not candidate.is_dir():
        raise StartupCleanupError("清理目标不是目录。")
    resolved = candidate.resolve()
    if resolved.parent != root_resolved:
        raise StartupCleanupError("清理路径越出数据目录。")
    return resolved


def cleanup_thread_files(data_dir: Path, thread_id: str, run_ids: list[str]) -> None:
    """只删除由 thread_id / run_id 派生、且位于数据目录内的产物目录。"""

    for run_id in run_ids:
        for folder in RUN_RESOURCE_DIRS:
            target = contained_resource_dir(data_dir / folder, run_id)
            if target is not None:
                shutil.rmtree(target)
    plans = contained_resource_dir(data_dir / "plans", thread_id)
    if plans is not None:
        shutil.rmtree(plans)


def delete_checkpoint_threads(checkpoint_db: Path, keys: list[str]) -> None:
    from agent.core.persistence import make_checkpointer

    unique_keys: list[str] = []
    for key in keys:
        if not RESOURCE_ID.fullmatch(key):
            raise StartupCleanupError("清理标识无效。")
        if key not in unique_keys:
            unique_keys.append(key)
    if not unique_keys:
        return
    saver = make_checkpointer(checkpoint_db)
    try:
        for key in unique_keys:
            saver.delete_thread(key)
    finally:
        conn = getattr(saver, "conn", None)
        if conn is not None:
            conn.close()


def delete_pending_thread(
    store: LocalSqliteStore,
    thread_id: str,
    *,
    data_dir: Path,
    checkpoint_db: Path | None = None,
    delete_checkpoint: Callable[[str], None] | None = None,
) -> bool:
    """清理已标记会话的外部资源，成功后再删除业务行。失败只记录错误。"""

    try:
        run_ids = store.list_thread_run_ids(thread_id)
        cleanup_thread_files(data_dir, thread_id, run_ids)
        keys = [*run_ids, thread_id]
        if delete_checkpoint is not None:
            for key in keys:
                if not RESOURCE_ID.fullmatch(key):
                    raise StartupCleanupError("清理标识无效。")
                delete_checkpoint(key)
        elif checkpoint_db is not None:
            delete_checkpoint_threads(checkpoint_db, keys)
        else:
            raise StartupCleanupError("缺少 checkpoint 清理方式。")
        removed = store.finalize_delete_thread(thread_id)
        return removed or store.get_thread(thread_id) is None
    except Exception as exc:
        logger.error(
            "会话清理未完成：thread_id=%s error=%s",
            thread_id,
            redact_deletion_error(str(exc)),
        )
        store.record_thread_deletion_error(thread_id, str(exc))
        return False


def repair_open_business_state(
    store: LocalSqliteStore,
    *,
    data_dir: Path,
    checkpoint_db: Path,
) -> None:
    """迁移之后中断残留运行，再重试标记删除的会话和模型档案。"""

    from agent.core.model_profiles import delete_profile

    store.interrupt_leftover_runs()
    for thread in store.list_deletion_pending_threads():
        delete_pending_thread(
            store,
            thread["thread_id"],
            data_dir=data_dir,
            checkpoint_db=checkpoint_db,
        )
    for profile in store.list_model_profiles():
        if profile["deletion_pending"]:
            delete_profile(store, profile["profile_id"])
