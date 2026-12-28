"""Explicit publication grants scoped to the current run and target."""

import re
import subprocess
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock

from agent.backends.permissions import scrub_subprocess_env

_REPO = re.compile(
    r"(?:(?:https://github\.com/)|(?<![\w./:-]))"
    r"([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+?)(?:/pull/([1-9]\d*))?"
    r"(?=$|[^A-Za-z0-9_./-])", re.IGNORECASE,
)
_REMOTE_ACTION = re.compile(
    r"^(?:(?:请|帮我)\s*)?(?:(?:在|给|为)\s*)?"
    r"(?:(?:当前项目|当前仓库|本项目|本仓库)\s*)?"
    r"(?:"
    r"(?:https://github\.com/[^\s，。！？]+\s*)?"
    r"(?:(?P<comment>(?:发布|添加|发表)\s*(?:(?:PR|Pull Request)\s*)?(?:一条)?评论|评论|(?:post|publish)\s+(?:a\s+)?comment)"
    r"|(?P<create>(?:创建|新建|发起|发布)\s*(?:PR|Pull Request)|open\s+(?:a\s+)?(?:PR|pull request)))"
    r")", re.IGNORECASE,
)
_CURRENT_REPO = re.compile(r"当前项目|当前仓库|本项目|本仓库")
_ORIGIN = re.compile(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                     r"([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9_.-]+)/?", re.IGNORECASE)
_GIT_ACTIONS = {
    "commit": re.compile(r"(?:git\s+commit|提交(?:代码|改动|并推送)|(?:请|帮我)提交)", re.IGNORECASE),
    "push": re.compile(r"(?:git\s+push|推送)", re.IGNORECASE),
    "pull": re.compile(r"(?:git\s+pull|拉取|同步远程|更新远程|拉一下)", re.IGNORECASE),
    "fetch": re.compile(r"(?:git\s+fetch|获取远程)", re.IGNORECASE),
}


@dataclass
class GitHubGrant:
    action: str
    owner: str
    repo: str
    number: int | None
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _used: bool = field(default=False, init=False, repr=False)

    def claim(self) -> bool:
        with self._lock:
            if self._used:
                return False
            self._used = True
            return True


github_grant: ContextVar[GitHubGrant | None] = ContextVar("github_grant", default=None)
local_git_actions: ContextVar[frozenset[str]] = ContextVar("local_git_actions", default=frozenset())


def requested_publication(prompt: str, project_root: Path | None = None) -> GitHubGrant | None:
    """Recognize a direct publication instruction with one named GitHub target."""
    text = prompt.strip()
    action_text = re.split(r"[：:\n](?!//)", text, maxsplit=1)[0]
    if any(marker in action_text for marker in ("不要", "禁止", "仅分析", "只分析", "怎么", "如何", "是否")):
        return None
    if re.search(r"(?:并|之后|然后|同时|再)(?:帮我)?(?:修改|修复|新增|实现|开发|重构)", action_text):
        return None
    action = _REMOTE_ACTION.match(text)
    if action is None:
        return None
    creation = action["create"] is not None
    targets = set(_REPO.findall(action_text))
    if not targets and project_root is not None and _CURRENT_REPO.search(action_text):
        target = _origin_target(project_root)
        if target is not None:
            prs = set(re.findall(r"(?:PR\s*#?\s*|#)([1-9]\d*)", action_text, re.IGNORECASE))
            if len(prs) <= 1:
                targets.add((*target, next(iter(prs), "")))
    if len(targets) != 1:
        return None
    owner, repo, number = targets.pop()
    if creation == bool(number):
        return None
    return GitHubGrant(
        "open_github_pull_request" if creation else "publish_github_pr_comment",
        owner.lower(), repo.removesuffix(".git").lower(), int(number) if number else None,
    )


def _origin_target(root):
    try:
        value = subprocess.run(
            ["git", "-C", str(root), "config", "--local", "--get", "remote.origin.url"],
            env=scrub_subprocess_env(), capture_output=True, timeout=3, check=True, text=True,
            encoding="utf-8", errors="replace",
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    match = _ORIGIN.fullmatch(value)
    return match.groups() if match else None


def requested_git_actions(prompt: str) -> frozenset[str]:
    if re.match(r"^(?:(?:请|帮我)\s*)?(?:如何|怎么|解释|分析|检查|能否|是否)", prompt):
        return frozenset()
    actions = set()
    for name, pattern in _GIT_ACTIONS.items():
        match = pattern.search(prompt)
        if match and not any(marker in prompt[max(0, match.start() - 8):match.start()]
                             for marker in ("不要", "无需", "禁止", "不必", "别")):
            actions.add(name)
    return frozenset(actions)
