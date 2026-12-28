"""GitHub Pull Request 工具入口。

协议实现在 `github_api.py`。读取工具挂给主 Agent 和 Reviewer，公开仓库可以匿名读。
写工具和目标由本轮用户指令授权。Token 从 Windows 凭据管理器读取。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.tools import tool

from agent.core import credentials
from agent.core.cancellation import current_cancellation
from agent.core.run_permissions import github_grant
from agent.reviewer_diff import DiffFile, DiffSummary, parse_unified_diff, review_evidence
from agent.tools.github_api import GitHubClient, RequestsTransport


def resolve_github_token() -> str | None:
    """Load the single GitHub Token from the current user's credential store."""

    return credentials.read(credentials.GITHUB_TARGET)


def recorded_github_write_actions() -> frozenset[str]:
    """Return the action granted by the run manager."""
    grant = github_grant.get()
    return frozenset({grant.action}) if grant else frozenset()


def build_github_client() -> GitHubClient:
    cancellation = current_cancellation.get()
    return GitHubClient(
        token=resolve_github_token(), transport=RequestsTransport(),
        is_cancelled=(lambda: cancellation.requested) if cancellation is not None else None,
    )


_client_factory: Callable[[], GitHubClient] = build_github_client


def set_github_client_factory(factory: Callable[[], GitHubClient] | None) -> None:
    """测试或后续凭据接入时替换客户端。传 None 恢复默认工厂。"""

    global _client_factory
    _client_factory = factory or build_github_client


def authorize_github_write(action: str, owner: str = "", repo: str = "", number: int | None = None) -> dict[str, Any] | None:
    """返回 None 才允许发写请求。没有服务端记录时拒绝，且不访问网络。"""

    grant = github_grant.get()
    if grant and (action, owner.lower(), repo.lower(), number) == (grant.action, grant.owner, grant.repo, grant.number):
        if grant.claim():
            return None
        return {
            "ok": False, "code": "github_write_already_attempted",
            "error": "本轮已尝试该写操作。请先查询结果，禁止自动重发。",
            "result_unknown": False, "action": action,
        }
    return {
        "ok": False,
        "code": "not_implemented",
        "error": "GitHub 写操作还不能执行：本轮没有服务端记录的授权，本次没有向 GitHub 发送写请求。",
        "result_unknown": False,
        "action": action,
    }


def visible_github_tools(*, reviewer: bool) -> list[Any]:
    """主 Agent 和 Reviewer 都能读取 PR。写工具只挂给已授权的主 Agent。"""

    tools: list[Any] = [get_github_pull_request_context]
    if reviewer:
        return tools
    allowed = recorded_github_write_actions()
    if "open_github_pull_request" in allowed:
        tools.append(open_github_pull_request)
    if "publish_github_pr_comment" in allowed:
        tools.append(publish_github_pr_comment)
    return tools


@tool("get_github_pull_request_context", parse_docstring=True)
def get_github_pull_request_context(owner: str, repo: str, number: int) -> dict[str, Any]:
    """读取 GitHub.com 上一个 Pull Request 的元信息、提交、变更文件和普通评论。

    只访问 api.github.com。公开仓库可以不带 Token。不会修改远程仓库。

    Args:
        owner: 仓库所有者。
        repo: 仓库名，不含所有者。
        number: Pull Request 编号。

    Returns:
        包含 pull_request、commits、files、comments 的字典。列表或 patch 被截断时会明确标记。
    """

    try:
        result = _client_factory().pull_request_context(owner, repo, number)
    except credentials.CredentialError as exc:
        return {"ok": False, "code": exc.code, "error": exc.message}
    evidence = review_evidence.get()
    if evidence is not None and result.get("ok"):
        files = []
        patches = []
        for item in result["files"]["items"]:
            name, patch = item["filename"], item["patch"]
            if not isinstance(name, str) or not name:
                continue
            if patch:
                raw = f"--- a/{name}\n+++ b/{name}\n{patch}"
                files.extend(parse_unified_diff(raw).files)
                patches.append(raw)
            else:
                files.append(DiffFile(name))
        try:
            source = f"GitHub {owner}/{repo}#{number}"
            evidence.remember(DiffSummary(source, None, tuple(files), "\n".join(patches)), source)
        except ValueError as exc:
            return {"ok": False, "code": "review_basis_conflict", "error": str(exc)}
    return result


@tool("open_github_pull_request", parse_docstring=True)
def open_github_pull_request(
    owner: str,
    repo: str,
    head: str,
    title: str,
    body: str,
    base: str | None = None,
) -> dict[str, Any]:
    """创建 GitHub Pull Request，或复用相同 head/base 的开放 Pull Request。

    不执行 commit 或 push。head 必须已经在远程。不传 base 时使用仓库默认分支。
    运行授权未接入时，这个入口不会发送写请求。

    Args:
        owner: 仓库所有者。
        repo: 仓库名，不含所有者。
        head: 已推送的头分支；来自 fork 时使用 `用户:分支`。
        title: Pull Request 标题。
        body: Pull Request 正文。
        base: 目标分支。不传则读取仓库默认分支，不会假定 main 或 master。

    Returns:
        包含编号、URL 和是否复用已有 Pull Request 的字典。
    """

    blocked = authorize_github_write("open_github_pull_request", owner, repo)
    if blocked is not None:
        return blocked
    return _client_factory().open_pull_request(owner, repo, head, title, body, base=base)


@tool("publish_github_pr_comment", parse_docstring=True)
def publish_github_pr_comment(owner: str, repo: str, number: int, body: str) -> dict[str, Any]:
    """在 Pull Request 会话中发布一条普通评论。

    使用 issue comments 接口，不发布逐行 review comment。
    相同正文也不会被合并。运行授权未接入时，这个入口不会发送写请求。

    Args:
        owner: 仓库所有者。
        repo: 仓库名，不含所有者。
        number: Pull Request 编号。
        body: 评论正文。

    Returns:
        包含评论 ID 和 URL 的字典。
    """

    blocked = authorize_github_write("publish_github_pr_comment", owner, repo, number)
    if blocked is not None:
        return blocked
    return _client_factory().publish_comment(owner, repo, number, body)
