"""Prove that cancellation and owner-process exit stop a Windows command tree."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agent.core.cancellation import Cancellation
from agent.core.process_registry import managed_process, recover_command_jobs
from agent.core.single_instance import SingleInstanceError, acquire_single_instance, release_single_instance

CHILD = "from pathlib import Path; import os, sys, time; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
ROOT = "import subprocess, sys; subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]], check=False)"


def child_handle(marker):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if marker.exists():
            value = marker.read_text().strip()
            if value:
                break
        time.sleep(0.02)
    else:
        raise AssertionError("Managed child did not start")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, int(value))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


def verify_cancel(marker):
    cancellation = Cancellation()
    errors = []

    def run():
        try:
            with managed_process([sys.executable, "-c", ROOT, CHILD, str(marker)], cancellation=cancellation) as (process, _):
                process.wait(timeout=20)
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=run, daemon=True)
    worker.start()
    kernel, handle = child_handle(marker)
    try:
        cancellation.cancel()
        worker.join(10)
        assert not worker.is_alive() and not errors, errors
        assert kernel.WaitForSingleObject(handle, 0) == 0, "Command descendant is still alive"
    finally:
        kernel.CloseHandle(handle)


def verify_owner_exit(marker):
    code = (
        "import sys; from agent.core.process_registry import managed_process\n"
        "from agent.core.cancellation import Cancellation, current_cancellation\n"
        "current_cancellation.set(Cancellation())\n"
        "with managed_process([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3]]) as (process, _):\n"
        "    process.wait()\n"
    )
    data_dir = marker.parent / "data"
    jobs = data_dir / "runtime" / "jobs"
    process = subprocess.Popen(
        [sys._base_executable, "-c", code, ROOT, CHILD, str(marker)],
        cwd=Path(__file__).resolve().parents[1], creationflags=subprocess.CREATE_NO_WINDOW,
        env={**os.environ, "ARH_DATA_DIR": str(data_dir),
             "PYTHONPATH": os.pathsep.join(entry for entry in sys.path if entry)},
    )
    try:
        kernel, handle = child_handle(marker)
        try:
            process.kill()
            process.wait(timeout=5)
            assert kernel.WaitForSingleObject(handle, 5000) == 0, "Job descendant survived owner exit"
            assert list(jobs.glob("*.job")), "The crashed process should leave a job marker"
            recover_command_jobs(jobs)
            assert not list(jobs.glob("*.job"))
        finally:
            kernel.CloseHandle(handle)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def main():
    if os.name != "nt":
        print("Windows Job verification requires Windows")
        return
    with tempfile.TemporaryDirectory(prefix="arh-job-verify-") as path:
        verify_cancel(Path(path) / "cancel")
        verify_owner_exit(Path(path) / "crash")
    with patch("agent.core.single_instance.mutex_name", return_value=f"Local\\ARH-check-{uuid4()}"):
        lock = acquire_single_instance()
        try:
            try:
                duplicate = acquire_single_instance()
            except SingleInstanceError:
                pass
            else:
                release_single_instance(duplicate)
                raise AssertionError("Duplicate backend acquired the same instance lock")
        finally:
            release_single_instance(lock)
    print("Windows Job tree cancellation, forced owner exit and instance lock passed")


if __name__ == "__main__":
    main()
