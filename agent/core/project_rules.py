"""Read project instructions for a specific file or directory."""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from agent.backends.workspace import VIRTUAL_PROJECT, RunWorkspace
from agent.core.projects import ProjectPathError, resolve_within_root

RULE_FILENAME = "AGENTS.md"
MAX_RULE_BYTES = 12_000


@dataclass(frozen=True)
class ProjectRule:
    path: str
    scope: str
    status: str
    text: str = ""

    def source_info(self) -> dict[str, str]:
        return {"path": self.path, "scope": self.scope, "status": self.status}


class ProjectRules:
    def __init__(self, workspace: RunWorkspace) -> None:
        self.workspace = workspace
        project = next(mount for mount in workspace.mounts if mount.virtual == VIRTUAL_PROJECT)
        self.root = Path(project.root)

    def for_path(
        self, path: str = VIRTUAL_PROJECT, *, directory: bool = False,
        cache: dict[Path, ProjectRule | None] | None = None,
    ) -> list[ProjectRule]:
        """Return sources in inheritance order, including any rules that failed to load."""

        candidate = PureWindowsPath(path)
        if candidate.is_absolute() and not candidate.is_relative_to(self.root):
            raise PermissionError("拒绝访问：项目规则无法查询该路径。")
        mount, resolved = self.workspace.resolve(path, write=False)
        if mount.virtual != VIRTUAL_PROJECT:
            return []
        target = Path(resolved)
        relative = target.relative_to(self.root)
        if _is_sensitive(relative):
            raise PermissionError("拒绝访问：项目规则无法查询该路径。")
        if not directory and relative.parts and not target.is_dir():
            relative = relative.parent

        rules = []
        current = self.root
        for part in ("", *relative.parts):
            current = current / part
            if cache is not None:
                if current not in cache:
                    cache[current] = self._read(current)
                rule = cache[current]
            else:
                rule = self._read(current)
            if rule is not None:
                rules.append(rule)
        return rules

    def _read(self, directory: Path) -> ProjectRule | None:
        relative = directory.relative_to(self.root)
        scope = VIRTUAL_PROJECT + (f"/{relative.as_posix()}" if relative.parts else "")
        source = directory / RULE_FILENAME
        path = f"{scope}/{RULE_FILENAME}"
        try:
            source.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            return ProjectRule(path, scope, "unreadable")

        try:
            resolved = Path(resolve_within_root(str(self.root), str(source), must_exist=True).path)
            if _is_sensitive(resolved.relative_to(self.root)):
                return ProjectRule(path, scope, "outside_scope")
            if not stat.S_ISREG(resolved.stat().st_mode):
                return ProjectRule(path, scope, "unreadable")
            with resolved.open("rb") as stream:
                raw = stream.read(MAX_RULE_BYTES + 1)
            if len(raw) > MAX_RULE_BYTES:
                return ProjectRule(path, scope, "too_large")
            return ProjectRule(path, scope, "loaded", raw.decode("utf-8-sig").strip())
        except ProjectPathError as exc:
            status = "outside_scope" if exc.code == "project_path_denied" else "unreadable"
            return ProjectRule(path, scope, status)
        except (OSError, UnicodeError):
            return ProjectRule(path, scope, "unreadable")


def _is_sensitive(relative: Path) -> bool:
    return any(part.casefold() == ".secrets" for part in relative.parts)
