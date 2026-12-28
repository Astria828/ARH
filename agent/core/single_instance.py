from __future__ import annotations

import ctypes
import logging
import os
from ctypes import wintypes

logger = logging.getLogger("agent.single_instance")

ERROR_ALREADY_EXISTS = 183
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True) if os.name == "nt" else None


class SingleInstanceError(RuntimeError):
    """当前 Windows 用户已有 ARH 后端实例。"""


class SingleInstanceLock:
    """用户级命名互斥锁，同一 Windows 用户只允许一个后端。"""

    def __init__(self, handle: int, name: str) -> None:
        self.handle = handle
        self.name = name

    def release(self) -> None:
        if os.name != "nt" or _kernel32 is None or not self.handle:
            self.handle = 0
            return
        _kernel32.ReleaseMutex(wintypes.HANDLE(self.handle))
        _kernel32.CloseHandle(wintypes.HANDLE(self.handle))
        self.handle = 0


def mutex_name() -> str:
    username = (os.environ.get("USERNAME") or os.environ.get("USER") or "user").strip() or "user"
    return f"Local\\ARH-backend-{username}"


def acquire_single_instance() -> SingleInstanceLock:
    """取得当前用户的 ARH 单实例锁。已被占用时立即失败。"""

    if os.name != "nt" or _kernel32 is None:
        raise SingleInstanceError("ARH 单实例锁仅支持 Windows。")

    name = mutex_name()
    handle = _kernel32.CreateMutexW(None, True, name)
    last_error = ctypes.get_last_error()
    if not handle:
        raise SingleInstanceError(f"无法创建 ARH 单实例锁：Win32 错误 {last_error}。")
    if last_error == ERROR_ALREADY_EXISTS:
        _kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise SingleInstanceError("已有 ARH 后端实例正在运行。请使用启动器重新打开界面，不要结束未知进程。")
    logger.info("已取得 ARH 单实例锁")
    return SingleInstanceLock(int(handle), name)


def release_single_instance(lock: SingleInstanceLock | None) -> None:
    if lock is None:
        return
    try:
        lock.release()
    except Exception:
        logger.warning("释放 ARH 单实例锁失败", exc_info=True)
