"""按本轮运行装配的文件 Backend。

`RunShellBackend` 把 `/project`、`/artifacts`、`/reviews`、`/temp`、`/skills`
映射到各自授权根。`/memories` 只暴露本轮项目记忆快照。
子进程环境不注入 Git 凭据。
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from deepagents.backends.protocol import (
    EditResult,
    ExecuteResponse,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.sandbox import BaseSandbox
from deepagents.backends.store import StoreBackend
from deepagents.backends.utils import create_file_data
from langgraph.store.memory import InMemoryStore
from agent.core.cancellation import check_cancelled, current_cancellation
from agent.core.process_registry import managed_process
from agent.core.project_environment import EnvironmentCommandError, ProjectEnvironment, command_observer
from agent.core.repo_memory import (
    PROJECT_MEMORY_STORE_KEY, ProjectMemory, get_project_memory, model_memory_text, project_memory_namespace,
)
from agent.core.run_permissions import local_git_actions

from .permissions import (
    WorkspacePermissionError,
    authorize_command,
    collect_secret_values,
    permission_mode_for_task_kind,
    scrub_subprocess_env,
)
from .workspace import (
    VIRTUAL_PROJECT,
    RunWorkspace,
    prepare_run_mounts,
)


_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9\-_.@+:~]+$")


@dataclass
class RunBackend:
    """本轮文件边界。composite 把 /memories 交给 StoreBackend，其余走 files。"""

    files: RunShellBackend
    composite: Any
    project_id: str
    run_id: str
    permission_mode: str
    memory: ProjectMemory


class _ReadOnlyMemoryBackend(StoreBackend):
    def write(self, file_path, content):
        return WriteResult(error="项目记忆仅通过项目设置或经验证的运行结果更新。")

    def edit(self, file_path, old_string, new_string, replace_all=False):
        return EditResult(error="项目记忆仅通过项目设置或经验证的运行结果更新。")

    def upload_files(self, files):
        return [FileUploadResponse(path=path, error="permission_denied") for path, _ in files]

    async def awrite(self, file_path, content):
        return self.write(file_path, content)

    async def aedit(self, file_path, old_string, new_string, replace_all=False):
        return self.edit(file_path, old_string, new_string, replace_all)

    async def aupload_files(self, files):
        return self.upload_files(files)


class RunShellBackend(BaseSandbox):
    """把 /project、/artifacts、/reviews、/temp、/skills 映射到各自授权根。"""

    def __init__(self, workspace: RunWorkspace, *, project_id: str, run_id: str, permission_mode: str, timeout: int = 120) -> None:
        self.run_workspace = workspace
        self.project_id = project_id
        self.run_id = run_id
        self.permission_mode = permission_mode
        self.default_timeout = timeout
        self._processes: set[subprocess.Popen[str]] = set()
        self._process_lock = threading.Lock()

    @property
    def id(self) -> str:
        return f"run-{self.run_id}"

    @property
    def workspace(self) -> Any:
        """给仍按单一工作区读取根目录的中间件一个项目根视图。"""

        root = next(mount.root for mount in self.run_workspace.mounts if mount.virtual == VIRTUAL_PROJECT)
        return type("_ProjectRoot", (), {"root": Path(root)})()

    @property
    def active_processes(self) -> int:
        with self._process_lock:
            return len(self._processes)

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        check_cancelled()
        try:
            argv = authorize_command(command, permission_mode=self.permission_mode)
        except WorkspacePermissionError as exc:
            return ExecuteResponse(output=str(exc), exit_code=126, truncated=False)
        if self.permission_mode == "write" and current_cancellation.get() is not None and argv[0].lower().removesuffix(".exe") == "git":
            local = {"status", "diff", "log", "show", "ls-files", "rev-parse", "branch", "switch", "checkout"}
            allowed = local_git_actions.get()
            if "commit" in allowed:
                local.add("add")
            if len(argv) < 2 or argv[1] not in local | allowed:
                return ExecuteResponse(output="本轮没有明确授权这项 Git 操作。", exit_code=126, truncated=False)
        environment = ProjectEnvironment(self.workspace.root)
        try:
            command_env = environment.resolve_command(argv)
        except EnvironmentCommandError as exc:
            return ExecuteResponse(output=str(exc), exit_code=exc.exit_code, truncated=False)
        observer = command_observer.get()
        if observer is not None:
            details = {
                "cwd": environment.virtual_directory(command_env.cwd),
                "executable": command_env.argv[0],
                "environment_source": command_env.source,
            }
            if command_env.entrypoint:
                details["entrypoint"] = command_env.entrypoint
            observer(details)
        env = command_env.child_env(scrub_subprocess_env())
        secrets = collect_secret_values()
        effective_timeout = timeout if timeout is not None else self.default_timeout
        with managed_process(
            command_env.argv,
            cwd=command_env.cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        ) as (process, terminate):
            with self._process_lock:
                self._processes.add(process)
            timed_out = False
            try:
                stdout, stderr = process.communicate(timeout=effective_timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                terminate()
                stdout, stderr = process.communicate()
            finally:
                with self._process_lock:
                    self._processes.discard(process)
        check_cancelled()
        output = stdout
        if stderr.strip():
            output = f"{output}\n<stderr>{stderr.strip()}</stderr>" if output else stderr.strip()
        if timed_out:
            output = f"命令执行超时：{effective_timeout} 秒\n{output}"
        output = _mask_secrets(output.rstrip(), secrets)
        return ExecuteResponse(
            output=output[:16000], exit_code=124 if timed_out else process.returncode,
            truncated=len(output) > 16000,
        )

    def ls(self, path: str) -> LsResult:
        try:
            resolved = Path(self._resolve(path, write=False))
            if not resolved.exists():
                return LsResult(entries=None, error=f"路径不存在：{path}")
            if not resolved.is_dir():
                return LsResult(entries=None, error=f"当前路径不是目录：{path}")
            entries = []
            for child in sorted(resolved.iterdir(), key=lambda item: item.name.lower()):
                try:
                    virtual = self.run_workspace.to_virtual(str(child))
                except PermissionError:
                    continue
                entries.append(_file_entry(child, virtual))
            return LsResult(entries=entries)
        except PermissionError as exc:
            return LsResult(entries=None, error=str(exc))

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            resolved = Path(self._resolve(file_path, write=False))
            if not resolved.exists():
                return ReadResult(error=f"文件不存在：{file_path}")
            if resolved.is_dir():
                return ReadResult(error=f"当前路径是目录，不能读取为文件：{file_path}")
            raw = resolved.read_bytes()
            try:
                text = raw.decode("utf-8")
                encoding = "utf-8"
            except UnicodeDecodeError:
                text = raw.decode("latin-1")
                encoding = "latin-1"
            lines = text.splitlines()
            if offset or limit:
                text = "\n".join(lines[int(offset) : int(offset) + int(limit)])
            stat = resolved.stat()
            return ReadResult(
                file_data={
                    "content": text,
                    "encoding": encoding,
                    "created_at": datetime.fromtimestamp(stat.st_ctime, UTC).isoformat(),
                    "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                }
            )
        except PermissionError as exc:
            return ReadResult(error=str(exc))

    def write(self, file_path: str, content: str) -> WriteResult:
        try:
            resolved = Path(self._resolve(file_path, write=True))
            if resolved.exists():
                return WriteResult(error=f"文件已存在，修改文件请使用 edit_file：{file_path}")
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8", newline="")
            return WriteResult(path=file_path)
        except PermissionError as exc:
            return WriteResult(error=str(exc))

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:
        try:
            resolved = Path(self._resolve(file_path, write=True))
            if not resolved.exists():
                return EditResult(error=f"文件不存在：{file_path}")
            if resolved.is_dir():
                return EditResult(error=f"当前路径是目录，不能修改为文件：{file_path}")
            text = resolved.read_text(encoding="utf-8")
            count = text.count(old_string)
            if count == 0:
                return EditResult(error=f"没有找到要替换的内容：{old_string}")
            if count > 1 and not replace_all:
                return EditResult(error=f"要替换的内容出现 {count} 次，请设置 replace_all=True 或提供更精确片段。")
            updated = text.replace(old_string, new_string, -1 if replace_all else 1)
            resolved.write_text(updated, encoding="utf-8", newline="")
            return EditResult(path=file_path, occurrences=count if replace_all else 1)
        except PermissionError as exc:
            return EditResult(error=str(exc))

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        try:
            base = Path(self._resolve(path or VIRTUAL_PROJECT, write=False))
            matches = []
            children = [base] if base.is_file() else [item for item in base.rglob("*")]
            for child in children:
                try:
                    virtual = self.run_workspace.to_virtual(str(child))
                except PermissionError:
                    continue
                if fnmatch.fnmatch(virtual, pattern) or fnmatch.fnmatch(child.name, pattern):
                    matches.append(_file_entry(child, virtual))
            return GlobResult(matches=matches)
        except PermissionError as exc:
            return GlobResult(matches=None, error=str(exc))

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None) -> GrepResult:
        try:
            base = Path(self._resolve(path or VIRTUAL_PROJECT, write=False))
            files = [base] if base.is_file() else [item for item in base.rglob("*") if item.is_file()]
            matches = []
            for file in files:
                if glob and not fnmatch.fnmatch(file.name, glob):
                    continue
                try:
                    virtual = self.run_workspace.to_virtual(str(file))
                    lines = file.read_text(encoding="utf-8", errors="ignore").splitlines()
                except (PermissionError, OSError):
                    continue
                for line_no, line in enumerate(lines, 1):
                    if pattern in line:
                        matches.append({"path": virtual, "line": line_no, "text": line})
            return GrepResult(matches=matches)
        except PermissionError as exc:
            return GrepResult(matches=None, error=str(exc))

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        responses: list[FileUploadResponse] = []
        for path, content in files:
            try:
                resolved = Path(self._resolve(path, write=True))
                resolved.parent.mkdir(parents=True, exist_ok=True)
                resolved.write_bytes(content)
                responses.append(FileUploadResponse(path=path, error=None))
            except PermissionError as exc:
                responses.append(FileUploadResponse(path=path, error=str(exc)))
        return responses

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        responses: list[FileDownloadResponse] = []
        for path in paths:
            try:
                resolved = Path(self._resolve(path, write=False))
                if not resolved.is_file():
                    responses.append(FileDownloadResponse(path=path, content=None, error="file_not_found"))
                    continue
                responses.append(FileDownloadResponse(path=path, content=resolved.read_bytes(), error=None))
            except PermissionError as exc:
                responses.append(FileDownloadResponse(path=path, content=None, error=str(exc)))
        return responses

    def _resolve(self, path: str, *, write: bool) -> str:
        check_cancelled()
        _mount, resolved = self.run_workspace.resolve(path, write=write)
        return resolved


def build_run_backend(
    *,
    project_id: str,
    project_root: str,
    run_id: str,
    task_kind: str,
    data_dir: Path,
    skills_dir: Path,
    store: Any | None = None,
    timeout: int = 120,
) -> RunBackend:
    """为本轮运行创建文件 Backend 和按 project_id 隔离的记忆 Backend。"""

    if not _NAMESPACE_RE.fullmatch(project_id):
        raise ValueError("project_id 包含记忆命名空间不允许的字符。")
    mode = permission_mode_for_task_kind(task_kind)
    mounts = prepare_run_mounts(
        project_root=project_root,
        run_id=run_id,
        permission_mode=mode,
        data_dir=data_dir,
        skills_dir=skills_dir,
    )
    files = RunShellBackend(
        RunWorkspace(mounts),
        project_id=project_id,
        run_id=run_id,
        permission_mode=mode,
        timeout=timeout,
    )
    from deepagents.backends.composite import CompositeBackend

    memory = get_project_memory(store, project_id) if store is not None else ProjectMemory()
    routes = {}
    content = model_memory_text(memory)
    if content:
        namespace = project_memory_namespace(project_id)
        snapshot = InMemoryStore()
        snapshot.put(namespace, PROJECT_MEMORY_STORE_KEY, create_file_data(content))
        routes["/memories/"] = _ReadOnlyMemoryBackend(store=snapshot, namespace=lambda _runtime: namespace)
    composite = CompositeBackend(default=files, routes=routes)
    return RunBackend(
        files=files,
        composite=composite,
        project_id=project_id,
        run_id=run_id,
        permission_mode=mode,
        memory=memory,
    )


def _file_entry(path: Path, virtual: str) -> dict[str, Any]:
    stat = path.stat()
    return {
        "path": virtual,
        "is_dir": path.is_dir(),
        "size": stat.st_size if path.is_file() else 0,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
    }


def _mask_secrets(text: str, secrets: list[str]) -> str:
    masked = text
    for secret in secrets:
        masked = masked.replace(secret, "***")
    return masked
