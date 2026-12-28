from __future__ import annotations

"""本轮运行的虚拟路径映射。

`RunWorkspace` 把 `/project`、`/artifacts`、`/reviews`、`/temp`、`/skills`
解析到各自授权根，并确认最终路径仍在授权根内。
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Sequence

from agent.core.projects import (
    ProjectPathError,
    path_key,
    resolve_existing_directory,
    resolve_within_root,
)

from .permissions import assert_path_inside


VIRTUAL_PROJECT = "/project"
VIRTUAL_ARTIFACTS = "/artifacts"
VIRTUAL_REVIEWS = "/reviews"
VIRTUAL_TEMP = "/temp"
VIRTUAL_SKILLS = "/skills"
VIRTUAL_MEMORIES = "/memories"

FILESYSTEM_VIRTUAL_ROOTS = (
    VIRTUAL_PROJECT,
    VIRTUAL_ARTIFACTS,
    VIRTUAL_REVIEWS,
    VIRTUAL_TEMP,
    VIRTUAL_SKILLS,
)


@dataclass(frozen=True)
class RunMount:
    """一个虚拟路径前缀对应的授权根。access 为 read 时拒绝写入。"""

    virtual: str
    root: str
    access: str


class RunWorkspace:
    """按本轮运行映射虚拟路径，并用最终路径确认仍在授权根内。"""

    def __init__(self, mounts: Sequence[RunMount]) -> None:
        if not mounts:
            raise ValueError("至少要有一个授权目录。")
        for mount in mounts:
            if mount.access not in {"read", "write"}:
                raise ValueError(f"无效的访问方式：{mount.access}")
            if mount.virtual not in FILESYSTEM_VIRTUAL_ROOTS:
                raise ValueError(f"不能把 {mount.virtual} 映射成项目文件。")
        self.mounts = tuple(mounts)

    def mount_for_virtual(self, path: str) -> tuple[RunMount, str]:
        """返回虚拟路径对应的授权根，以及根内的相对部分。"""

        normalized = _normalize_virtual(path)
        if normalized == VIRTUAL_MEMORIES or normalized.startswith(VIRTUAL_MEMORIES + "/"):
            raise PermissionError("记忆不映射为项目内文件。")
        matches: list[tuple[RunMount, str]] = []
        for mount in self.mounts:
            prefix = mount.virtual
            if normalized == prefix or normalized.startswith(prefix + "/"):
                matches.append((mount, normalized[len(prefix) :].lstrip("/")))
        if not matches:
            raise PermissionError("拒绝访问：未知虚拟路径。")
        mount, relative = max(matches, key=lambda item: len(item[0].virtual))
        if relative and _is_absolute_text(relative):
            raise PermissionError("拒绝访问：路径超出授权目录。")
        return mount, relative

    def resolve(self, path: str, *, write: bool) -> tuple[RunMount, str]:
        """解析虚拟路径或绝对路径。写操作还要检查该根是否可写。"""

        text = str(path).strip()
        if not text:
            text = VIRTUAL_PROJECT
        if _is_absolute_text(text):
            mount, resolved = self._resolve_absolute(text)
        else:
            mount, relative = self.mount_for_virtual(text if text.startswith("/") else f"{VIRTUAL_PROJECT}/{text}")
            if not relative:
                resolved = resolve_existing_directory(mount.root).path
            else:
                try:
                    resolved = resolve_within_root(mount.root, relative.replace("/", "\\"), must_exist=False).path
                except ProjectPathError as exc:
                    raise PermissionError(f"拒绝访问：{exc.message}") from exc
        if write and mount.access != "write":
            raise PermissionError(_write_denied_message(mount))
        return mount, resolved

    def to_virtual(self, real_path: str) -> str:
        """把已确认在授权根内的真实路径转回虚拟路径。"""

        for mount in sorted(self.mounts, key=lambda item: len(item.root), reverse=True):
            try:
                resolved = resolve_within_root(mount.root, real_path, must_exist=False)
            except ProjectPathError:
                continue
            if resolved.path_key == path_key_of(mount.root):
                return mount.virtual
            try:
                relative = PureWindowsPath(resolved.path).relative_to(PureWindowsPath(mount.root))
            except ValueError:
                continue
            return mount.virtual + "/" + relative.as_posix()
        raise PermissionError("拒绝访问：路径超出授权目录。")

    def _resolve_absolute(self, path: str) -> tuple[RunMount, str]:
        contained: list[tuple[RunMount, str]] = []
        for mount in self.mounts:
            try:
                resolved = resolve_within_root(mount.root, path, must_exist=False)
            except ProjectPathError as exc:
                if exc.code == "project_path_denied":
                    continue
                raise PermissionError(f"拒绝访问：{exc.message}") from exc
            contained.append((mount, resolved.path))
        if not contained:
            raise PermissionError("拒绝访问：路径超出授权目录。")
        mount, resolved = max(contained, key=lambda item: len(item[0].root))
        return mount, resolved


def prepare_run_mounts(
    *,
    project_root: str,
    run_id: str,
    permission_mode: str,
    data_dir: Path,
    skills_dir: Path,
) -> tuple[RunMount, ...]:
    """创建本轮数据目录并生成虚拟路径映射。不在用户项目里创建目录。"""

    if permission_mode not in {"read", "write"}:
        raise ValueError("permission_mode 只能是 read 或 write。")
    if not _safe_run_id(run_id):
        raise ValueError("run_id 只能包含字母、数字、下划线和短横线。")
    project = resolve_existing_directory(project_root)
    skills = resolve_existing_directory(str(skills_dir))
    data = resolve_existing_directory(str(data_dir))
    mounts = [
        RunMount(VIRTUAL_PROJECT, project.path, permission_mode),
        RunMount(VIRTUAL_SKILLS, skills.path, "read"),
    ]
    for virtual, folder in (
        (VIRTUAL_ARTIFACTS, "artifacts"),
        (VIRTUAL_REVIEWS, "reviews"),
        (VIRTUAL_TEMP, "temp"),
    ):
        # 父目录可能是指到数据目录外的 junction。先确认最终位置，再创建 run_id。
        parent = Path(data.path) / folder
        if os.path.lexists(parent):
            parent = Path(resolve_within_root(data.path, str(parent), must_exist=True).path)
        target = parent / run_id
        target.mkdir(parents=True, exist_ok=True)
        resolved = resolve_within_root(data.path, str(target), must_exist=True)
        mounts.append(RunMount(virtual, resolved.path, "write"))
    return tuple(mounts)


def _normalize_virtual(path: str) -> str:
    text = str(path).strip().replace("\\", "/")
    if not text or text == ".":
        return VIRTUAL_PROJECT
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if len(text) > 1:
        text = text.rstrip("/")
    return text


def _is_absolute_text(path: str) -> bool:
    return PureWindowsPath(path).is_absolute() or path.startswith("\\\\")


def _safe_run_id(run_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id))


def _write_denied_message(mount: RunMount) -> str:
    if mount.virtual == VIRTUAL_PROJECT:
        return "拒绝写入：当前任务只能读取项目文件。"
    if mount.virtual == VIRTUAL_SKILLS:
        return "拒绝写入：内置 Skill 只读。"
    return "拒绝写入：该目录只读。"


def path_key_of(path: str) -> str:
    return path_key(path)
