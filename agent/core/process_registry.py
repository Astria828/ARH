"""Own a command tree for its whole lifetime, including backend crashes on Windows."""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import time
from contextlib import contextmanager, nullcontext
from ctypes import wintypes
from functools import lru_cache
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

from agent.core.cancellation import current_cancellation


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD), ("minimum_set", ctypes.c_size_t),
        ("maximum_set", ctypes.c_size_t), ("active_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
        ("scheduling", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io", ctypes.c_uint64 * 6),
        ("memory", ctypes.c_size_t * 4),
    ]


class Accounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD), ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


class ProcessCleanupUnconfirmed(RuntimeError):
    """The scheduler must retain ownership until the command tree is verified gone."""


@lru_cache(maxsize=1)
def _windows():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, types, result in (
        ("CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE),
        ("OpenJobObjectW", [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE),
        ("SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL),
        ("AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        ("TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("QueryInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                        wintypes.DWORD, ctypes.c_void_p], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
        ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
    ):
        function = getattr(kernel, name)
        function.argtypes = types
        function.restype = result
    resume = ctypes.WinDLL("ntdll").NtResumeProcess
    resume.argtypes = [wintypes.HANDLE]
    resume.restype = ctypes.c_long
    return kernel, resume


class WindowsJob:
    def __init__(self, name=None, *, existing=False):
        self.kernel, self.resume = _windows()
        self._lock = Lock()
        self._members = {}
        # Null security attributes make the handle non-inheritable.
        self.handle = (
            self.kernel.OpenJobObjectW(0x000C, False, name) if existing
            else self.kernel.CreateJobObjectW(None, name)
        )
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if existing:
            return
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            raise ctypes.WinError(ctypes.get_last_error())

    def start(self, process):
        if self.resume(int(process._handle)) != 0:
            raise OSError("无法恢复已加入 ARH Job 的进程。")

    def terminate(self):
        with self._lock:
            for pid in self._process_ids():
                if pid not in self._members:
                    handle = self.kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                    if handle:
                        self._members[pid] = handle
            if not self.kernel.TerminateJobObject(self.handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())

    def _process_ids(self):
        size = 16
        while True:
            class ProcessList(ctypes.Structure):
                _fields_ = [("assigned", wintypes.DWORD), ("listed", wintypes.DWORD),
                            ("pids", ctypes.c_size_t * size)]

            result = ProcessList()
            if self.kernel.QueryInformationJobObject(
                self.handle, 3, ctypes.byref(result), ctypes.sizeof(result), None,
            ):
                return result.pids[:result.listed]
            code = ctypes.get_last_error()
            if code != 234:  # ERROR_MORE_DATA
                raise ctypes.WinError(code)
            size = max(size * 2, result.assigned)

    def drain(self):
        counts = Accounting()
        while True:
            if not self.kernel.QueryInformationJobObject(
                self.handle, 1, ctypes.byref(counts), ctypes.sizeof(counts), None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            if counts.active_processes == 0:
                break
            time.sleep(0.02)
        for handle in self._members.values():
            if self.kernel.WaitForSingleObject(handle, 0xFFFFFFFF) != 0:
                raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        for handle in self._members.values():
            self.kernel.CloseHandle(handle)
        self._members.clear()
        self.kernel.CloseHandle(self.handle)


def _job_name(identifier):
    return f"Local\\ARH-command-{identifier}"


def recover_command_jobs(directory: Path):
    """After taking the instance mutex, drain jobs left by the prior owner."""
    if os.name != "nt" or not directory.exists():
        return
    for marker in directory.glob("*.job"):
        try:
            identifier = UUID(marker.stem)
        except ValueError:
            continue
        _recover_job(_job_name(identifier))
        marker.unlink(missing_ok=True)


def _recover_job(name):
    try:
        job = WindowsJob(name, existing=True)
    except OSError as exc:
        if exc.winerror == 2:  # ERROR_FILE_NOT_FOUND
            return
        raise
    try:
        job.terminate()
        job.drain()
    finally:
        job.close()


@contextmanager
def managed_process(argv, *, cancellation=None, **kwargs):
    run_cancellation = current_cancellation.get()
    cancellation = cancellation or run_cancellation
    if cancellation is not None:
        cancellation.check()
    marker = None
    name = None
    if os.name == "nt" and run_cancellation is not None:
        from agent.core.settings import RUNTIME_DIR

        directory = RUNTIME_DIR / "jobs"
        directory.mkdir(parents=True, exist_ok=True)
        identifier = uuid4()
        marker = directory / f"{identifier}.job"
        marker.touch(exist_ok=False)
        name = _job_name(identifier)
    job = None
    process = None
    assigned = False
    cleanup_failed = False
    try:
        if os.name == "nt":
            job = WindowsJob(name)
        options = {"creationflags": 0x00000004 | subprocess.CREATE_NO_WINDOW} if job else {"start_new_session": True}
        process = subprocess.Popen(argv, **options, **kwargs)
        if job:
            job.assign(process)
            assigned = True

        def terminate():
            if job:
                job.terminate()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        registration = cancellation.resource(terminate) if cancellation else nullcontext()
        with registration:
            if job:
                job.start(process)
            yield process, terminate
    finally:
        try:
            if process is not None:
                if assigned:
                    try:
                        job.terminate()
                        job.drain()
                    except OSError:
                        # Closing the sole Job handle is the second kill path.
                        cleanup_failed = True
                        job.close()
                        job = None
                        if name is not None:
                            try:
                                _recover_job(name)
                            except OSError as exc:
                                raise ProcessCleanupUnconfirmed() from exc
                            cleanup_failed = False
                        else:
                            raise
                    finally:
                        process.wait()
                else:
                    if not job:
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    elif process.poll() is None:
                        process.kill()
                    process.wait()
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        pipe.close()
        finally:
            if job:
                job.close()
            if marker is not None and not cleanup_failed:
                marker.unlink(missing_ok=True)
