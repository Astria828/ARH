"""Collect working-tree changes between the start and end of one write run."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from agent.backends.permissions import scrub_subprocess_env
from agent.store.artifact_access import CHANGE_SET_MAX_FILES

FILE_LIMIT = 1024 * 1024
TOTAL_LIMIT = 50 * FILE_LIMIT
ENTRY_LIMIT = 20_000
EXCLUDED_DIRECTORIES = {".git", ".venv", "node_modules", "__pycache__"}


@dataclass(frozen=True)
class FileState:
    identity: tuple
    kind: str
    text: str | None = None


@dataclass
class Snapshot:
    kind: str
    files: dict[str, FileState]
    note: str | None = None
    git_status: str | None = None
    git_head: str | None = None


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", "-C", str(root), *args],
        env=scrub_subprocess_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=10, check=True,
    ).stdout


def _walk(root: Path):
    def onerror(error):
        raise error

    for directory, folders, files in os.walk(root, onerror=onerror):
        folders[:] = sorted(
            name for name in folders if name not in EXCLUDED_DIRECTORIES
            and not _is_link(Path(directory, name))
        )
        for name in sorted(files):
            yield Path(directory, name).relative_to(root).as_posix()


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def capture(root: Path, *, kind: str | None = None) -> Snapshot:
    root = root.resolve(strict=True)
    git_status = None
    git_head = None
    if kind is None:
        try:
            kind = "git" if Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").strip())).resolve() == root else "files"
        except (FileNotFoundError, subprocess.CalledProcessError):
            kind = "files"
    if kind == "git":
        names = sorted(set(os.fsdecode(name) for name in _git(
            root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
        ).split(b"\0") if name))
        git_status = os.fsdecode(_git(root, "status", "--porcelain=v1", "-z", "-uno")[:8192])
        try:
            git_head = os.fsdecode(_git(root, "rev-parse", "--verify", "HEAD").strip())
        except subprocess.CalledProcessError:
            pass
    else:
        names = _walk(root)
    snapshot = Snapshot(kind, {}, git_status=git_status, git_head=git_head)
    remaining = TOTAL_LIMIT
    for index, name in enumerate(names):
        if index >= ENTRY_LIMIT:
            snapshot.note = "达到扫描文件数上限，结果仅覆盖已扫描文件。"
            break
        path = root / name
        if _is_link(path) or not path.resolve().is_relative_to(root):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        if info.st_size > FILE_LIMIT:
            snapshot.files[name] = FileState((info.st_size, info.st_mtime_ns, info.st_ctime_ns), "truncated")
            continue
        with path.open("rb") as stream:
            data = stream.read(FILE_LIMIT + 1)
        if len(data) > FILE_LIMIT:
            snapshot.files[name] = FileState((info.st_size, info.st_mtime_ns, info.st_ctime_ns), "truncated")
            continue
        identity = (hashlib.sha256(data).digest(),)
        try:
            decoded = data.decode("utf-8")
            if b"\0" in data:
                raise ValueError()
        except (UnicodeError, ValueError):
            snapshot.files[name] = FileState(identity, "binary")
            continue
        if len(data) > remaining:
            snapshot.files[name] = FileState(identity, "truncated")
            continue
        remaining -= len(data)
        snapshot.files[name] = FileState(identity, "text", decoded)
    return snapshot


def _patch(path: str, before: str | None, after: str | None) -> tuple[str, int, int]:
    old = [] if before is None else before.splitlines(keepends=True)
    new = [] if after is None else after.splitlines(keepends=True)
    if old == new and (before is None or after is None):
        return "", 0, 0
    lines = list(difflib.unified_diff(
        old, new, "/dev/null" if before is None else f"a/{path}",
        "/dev/null" if after is None else f"b/{path}",
    ))
    additions = sum(line.startswith("+") for line in lines[2:])
    deletions = sum(line.startswith("-") for line in lines[2:])
    result = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
    return result, additions, deletions


def collect_changes(before: Snapshot, after: Snapshot, output_dir: Path):
    rows = []
    coverage = before.note or after.note
    if coverage:
        # A missing entry on either side cannot show an addition/deletion after a partial scan.
        names = before.files.keys() & after.files.keys()
    else:
        names = before.files.keys() | after.files.keys()
    remaining = TOTAL_LIMIT
    for name in sorted(names):
        old, new = before.files.get(name), after.files.get(name)
        if old is not None and new is not None and old.identity == new.identity:
            continue
        if len(rows) == CHANGE_SET_MAX_FILES:
            coverage = "达到变更文件数上限，结果仅显示部分文件。"
            break
        change_type = "added" if old is None else "deleted" if new is None else "modified"
        states = [state for state in (old, new) if state is not None]
        kinds = {state.kind for state in states}
        item = {"path": name, "change_type": change_type}
        if "binary" in kinds:
            item.update(content_kind="binary", skip_reason="二进制文件")
        elif "truncated" in kinds:
            item.update(content_kind="truncated", skip_reason="超过文件或快照大小上限")
        else:
            old_text, new_text = old.text if old else None, new.text if new else None
            size = sum(len(state.text.encode("utf-8")) for state in states)
            if size > remaining:
                item.update(content_kind="truncated", skip_reason="超过变更快照大小上限")
            else:
                remaining -= size
                output_dir.mkdir(parents=True, exist_ok=True)
                _, additions, deletions = _patch(name, old_text, new_text)
                item.update(content_kind="text", additions=additions, deletions=deletions)
                for key, value in (("before_path", old_text), ("after_path", new_text)):
                    if value is not None:
                        filename = f"{len(rows)}-{key}.txt"
                        (output_dir / filename).write_bytes(value.encode("utf-8"))
                        item[key] = filename
        rows.append(item)
    return rows, coverage


def diff_file(row: dict, output_dir: Path) -> dict:
    result = {field: row[field] for field in (
        "path", "change_type", "additions", "deletions", "content_kind", "skip_reason",
    )}
    result["diff_text"] = None
    if result["content_kind"] == "text":
        texts = []
        for field in ("before_path", "after_path"):
            name = row[field]
            if name is None:
                texts.append(None)
                continue
            path = output_dir / name
            if not path.resolve().is_relative_to(output_dir.resolve()) or _is_link(path):
                raise OSError("快照路径不可读取")
            texts.append(path.read_bytes().decode("utf-8"))
        result["diff_text"] = _patch(row["path"], *texts)[0]
    return result
