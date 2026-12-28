from __future__ import annotations

import re
from dataclasses import dataclass
from threading import Lock
from typing import Final

from deepagents.backends.utils import create_file_data
from langgraph.store.base import BaseStore

from agent.backends.permissions import mask_secrets

PROJECT_MEMORY_NAMESPACE_PREFIX: Final[tuple[str, str]] = ("arh", "project-memory")
PROJECT_MEMORY_VIRTUAL_PATH = "/memories/project.md"
PROJECT_MEMORY_STORE_KEY = "/project.md"
MAX_PROJECT_MEMORY_CHARS = 24_000

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9\-_.@+:~]+$")
_memory_lock = Lock()
_SECRET = re.compile(
    r"\b(?:sk-[\w-]{12,}|gh[pousr]_\w{12,}|github_pat_\w{12,}|AKIA[A-Z0-9]{16})\b"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"""|(?i:\b(?:api[_ -]?key|access[_ -]?token|token|secret|password|authorization)\s*["']?\s*[:=]\s*["']?\S+)"""
)
_LOCAL_PATH = re.compile(
    r"(?<![A-Za-z0-9_/])[a-zA-Z]:[\\/]|\\\\[\w.-]+[\\/]|(?<!:)//[\w.-]+/|"
    r"""(?<![A-Za-z0-9_/:\\])/(?!/|(?:project|memories|reviews|artifacts|temp|skills)(?![\w.-]))[\w.~-]+"""
)
_TRANSCRIPT_LINE = re.compile(r"(?im)^\s*(?:[#>*-]+\s*)?(?:user|assistant|system|用户|助手|系统)\s*[:：]")
_TRANSCRIPT_ROLE = re.compile(r"""["']role["']\s*:\s*["'](?:user|assistant|system)["']""", re.I)


@dataclass(frozen=True)
class ProjectMemory:
    enabled: bool = True
    revision: int = 0
    content: str = ""
    updated_at: str | None = None


class ProjectMemoryConflict(Exception):
    """An update refers to a revision that has been superseded."""


class InvalidProjectMemory(ValueError):
    """The new Markdown is unsuitable for persistent project memory."""


def project_memory_namespace(project_id: str) -> tuple[str, ...]:
    if not _PROJECT_ID_RE.fullmatch(project_id or ""):
        raise ValueError("project_id 不能作为记忆命名空间。")
    return (*PROJECT_MEMORY_NAMESPACE_PREFIX, project_id)


def get_project_memory(store: BaseStore, project_id: str) -> ProjectMemory:
    item = store.get(project_memory_namespace(project_id), PROJECT_MEMORY_STORE_KEY)
    if item is None:
        return ProjectMemory()
    value = item.value
    content = value.get("content", "")
    if isinstance(content, list):
        content = "\n".join(line for line in content if isinstance(line, str))
    return ProjectMemory(
        enabled=value.get("enabled", True),
        revision=value.get("revision", 0),
        content=content if isinstance(content, str) and value.get("encoding") != "base64" else "",
        updated_at=value.get("modified_at"),
    )


def _unsafe_line(text: str) -> bool:
    return bool(_SECRET.search(text) or _LOCAL_PATH.search(text) or mask_secrets(text) != text)


def _looks_like_transcript(text: str) -> bool:
    return len(_TRANSCRIPT_LINE.findall(text)) >= 2 or len(_TRANSCRIPT_ROLE.findall(text)) >= 2


def model_memory_text(memory: ProjectMemory) -> str:
    if not memory.enabled or _looks_like_transcript(memory.content):
        return ""
    safe_lines = (line for line in memory.content.splitlines() if not _unsafe_line(line))
    return "\n".join(safe_lines)[:MAX_PROJECT_MEMORY_CHARS].strip()


def is_memory_tool_path(path: object) -> bool:
    if not isinstance(path, str):
        return False
    path = path.strip().replace("\\", "/").lstrip("/")
    return path == "memories" or path.startswith("memories/")


def _validate_content(content: str) -> None:
    if len(content) > MAX_PROJECT_MEMORY_CHARS:
        raise InvalidProjectMemory(f"项目记忆最多保存 {MAX_PROJECT_MEMORY_CHARS} 个字符。")
    if _unsafe_line(content) or _looks_like_transcript(content) or re.search(r"[\ud800-\udfff]", content):
        raise InvalidProjectMemory("请移除密钥、本机绝对路径或完整对话后再保存。")


def save_project_memory(
    store: BaseStore,
    project_id: str,
    *,
    expected_revision: int,
    content: str | None = None,
    enabled: bool | None = None,
    automatic: bool = False,
) -> ProjectMemory:
    # ARH has one server process. Commit control state and Markdown together in one Store item.
    with _memory_lock:
        current = get_project_memory(store, project_id)
        if current.revision != expected_revision or (automatic and not current.enabled):
            raise ProjectMemoryConflict()
        if content is not None:
            _validate_content(content)
        next_content = current.content if content is None else content
        next_enabled = current.enabled if enabled is None else enabled
        value = create_file_data(next_content)
        revision = current.revision + 1
        store.put(
            project_memory_namespace(project_id), PROJECT_MEMORY_STORE_KEY,
            {**value, "enabled": next_enabled, "revision": revision},
        )
        return ProjectMemory(next_enabled, revision, next_content, value["modified_at"])
