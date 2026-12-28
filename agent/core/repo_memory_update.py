from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from langgraph.store.base import BaseStore

from agent.core.projects import ProjectPathError, resolve_within_root
from agent.core.repo_memory import (
    InvalidProjectMemory, ProjectMemory, ProjectMemoryConflict, save_project_memory,
)

_REFERENCE_FILES = {
    "readme.md", "agents.md", "pyproject.toml", "package.json", "pytest.ini", "requirements.txt",
    "setup.cfg", "tox.ini", "makefile", "dockerfile", "compose.yaml", "compose.yml",
}
_SUCCESSFUL_ENTRY = re.compile(
    r"(?:(?:python(?:3)?|py) -m (?:pytest|unittest)(?: discover)?|pytest)(?: -[qv])?"
    r"|(?:npm|pnpm|yarn) (?:run )?(?:test(?::[\w.-]+)?|start|build)"
)
_MAX_AUTOMATIC_FACTS = 20


@dataclass(frozen=True)
class MemoryEvidence:
    tool: str
    target: str
    cwd: str = "/project"


def _reference_file(root: Path, target: str) -> str | None:
    if not target.startswith("/project/") or "\\" in target or len(target) > 240:
        return None
    relative = PurePosixPath(target.removeprefix("/project/"))
    if relative.name.casefold() not in _REFERENCE_FILES or any(part.startswith(".") for part in relative.parts):
        return None
    if not re.fullmatch(r"[\w./ -]+", relative.as_posix()):
        return None
    try:
        resolved = resolve_within_root(str(root), relative.as_posix(), must_exist=True)
    except ProjectPathError:
        return None
    if not Path(resolved.path).is_file():
        return None
    return relative.as_posix()


def _facts(root: Path, evidence: list[MemoryEvidence]) -> list[str]:
    facts = []
    for event in evidence:
        if event.tool == "read_file":
            reference = _reference_file(root, event.target)
            if reference:
                facts.append(f"- 已核对项目文件 `/project/{reference}`。")
        elif event.tool == "execute" and event.cwd == "/project":
            command = " ".join(event.target.split())
            if _SUCCESSFUL_ENTRY.fullmatch(command):
                facts.append(f"- 已在项目根成功运行 `{command}`。")
    return list(dict.fromkeys(facts))[:_MAX_AUTOMATIC_FACTS]


def update_project_memory_from_evidence(
    store: BaseStore,
    project_id: str,
    *,
    initial: ProjectMemory,
    root: Path,
    evidence: list[MemoryEvidence],
) -> bool:
    if not initial.enabled:
        return False
    existing = set(initial.content.splitlines())
    facts = [fact for fact in _facts(root, evidence) if fact not in existing]
    if not facts:
        return False
    heading = "## 已核对的项目事实"
    room = _MAX_AUTOMATIC_FACTS - sum(
        line.startswith(("- 已核对项目文件 ", "- 已在项目根成功运行 ")) for line in existing
    )
    if room <= 0:
        return False
    new_facts = "\n".join(facts[:room])
    if heading in existing:
        updated = re.sub(
            rf"^{re.escape(heading)}(?=\r?$)",
            lambda _: f"{heading}\n{new_facts}",
            initial.content, count=1, flags=re.M,
        )
    else:
        prefix = initial.content + "\n\n" if initial.content.strip() else ""
        updated = f"{prefix}{heading}\n{new_facts}\n"
    try:
        save_project_memory(
            store, project_id, expected_revision=initial.revision,
            content=updated, automatic=True,
        )
    except (ProjectMemoryConflict, InvalidProjectMemory):
        return False
    return True
