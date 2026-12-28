"""用假 HTTP 验证 GitHub PR 工具的协议，不访问真实 GitHub。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import agent.tools as tools_module
from agent.tools.github_api import (
    GitHubClient,
    GitHubLimits,
    HTTPCall,
    HTTPResult,
    ResponseLost,
)
from agent.tools.github_tools import (
    get_github_pull_request_context,
    open_github_pull_request,
    publish_github_pr_comment,
    resolve_github_token,
    set_github_client_factory,
)


OWNER = "octocat"
REPO = "hello-world"
TOKEN = "ghp_SUPERSECRETvalue"


class FakeTransport:
    def __init__(self, handler):
        self.calls: list[HTTPCall] = []
        self.handler = handler

    def send(self, request: HTTPCall) -> HTTPResult:
        self.calls.append(request)
        outcome = self.handler(request)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def json_result(status: int, payload, headers: dict[str, str] | None = None, url: str = "https://api.github.com/") -> HTTPResult:
    return HTTPResult(status_code=status, headers=headers or {}, text=json.dumps(payload), url=url)


def empty_result(status: int, headers: dict[str, str] | None = None) -> HTTPResult:
    return HTTPResult(status_code=status, headers=headers or {}, text="", url="https://api.github.com/")


def path_of(url: str) -> str:
    return urlsplit(url).path


def query_of(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def posts(transport: FakeTransport) -> list[HTTPCall]:
    return [call for call in transport.calls if call.method == "POST"]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def pull_payload(
    *,
    number: int = 7,
    head: str = "feature",
    base: str = "develop",
    owner: str = OWNER,
    title: str = "Add greeting",
) -> dict:
    user, ref = (head.split(":", 1) + [head])[:2] if ":" in head else (owner, head)
    if ":" not in head:
        user, ref = owner, head
    return {
        "number": number,
        "title": title,
        "body": "Explain the change",
        "state": "open",
        "html_url": f"https://github.com/{owner}/{REPO}/pull/{number}",
        "draft": False,
        "merged": False,
        "user": {"login": owner},
        "head": {
            "ref": ref,
            "sha": "abc123",
            "label": f"{user}:{ref}",
            "repo": {"name": REPO, "owner": {"login": user}},
        },
        "base": {"ref": base, "sha": "def456"},
    }


def route_context(request: HTTPCall, *, commits=None, files=None, comments=None, commit_headers=None, comment_headers=None):
    path = path_of(request.url)
    require(request.method == "GET", f"读取上下文不应写远程：{request.method} {path}")
    if path.endswith("/commits"):
        return json_result(200, [] if commits is None else commits, commit_headers)
    if path.endswith("/files"):
        return json_result(200, [] if files is None else files)
    if path.endswith("/comments"):
        require("/issues/" in path, f"普通评论必须走 issue comments：{path}")
        require("/pulls/" not in path, f"普通评论不能走 pulls comments：{path}")
        return json_result(200, [] if comments is None else comments, comment_headers)
    return json_result(200, pull_payload())


def test_public_context_without_token() -> None:
    transport = FakeTransport(lambda request: route_context(request, commits=[{"sha": "abc", "commit": {"message": "init", "author": {"name": "Ada"}}, "author": {"login": "ada"}}], files=[{"filename": "a.py", "status": "added", "additions": 1, "deletions": 0, "changes": 1, "patch": "@@ -0,0 +1 @@\n+hi"}], comments=[{"id": 9, "html_url": "https://github.com/octocat/hello-world/issues/7#issuecomment-9", "user": {"login": "ada"}, "body": "looks good", "created_at": "2026-09-25T00:00:00Z"}]))
    result = GitHubClient(token=None, transport=transport).pull_request_context(OWNER, REPO, 7)
    require(result["ok"] is True, result)
    require(result["pull_request"]["number"] == 7, result)
    require(result["commits"]["items"][0]["sha"] == "abc", result)
    require(result["files"]["items"][0]["patch_missing"] is False, result)
    require(result["comments"]["items"][0]["id"] == 9, result)
    paths = [path_of(call.url) for call in transport.calls]
    require(paths == [
        "/repos/octocat/hello-world/pulls/7",
        "/repos/octocat/hello-world/pulls/7/commits",
        "/repos/octocat/hello-world/pulls/7/files",
        "/repos/octocat/hello-world/issues/7/comments",
    ], paths)
    require(all("Authorization" not in call.headers for call in transport.calls), "匿名读取不能带 Token")
    require(all(call.headers.get("User-Agent") == "ARH" for call in transport.calls), "请求必须带固定 User-Agent")


def test_env_token_is_ignored() -> None:
    previous = {key: os.environ.get(key) for key in ("GITHUB_TOKEN", "GH_TOKEN", "GITEE_TOKEN")}
    os.environ["GITHUB_TOKEN"] = "ghp_from_env"
    os.environ["GH_TOKEN"] = "ghp_other_env"
    os.environ["GITEE_TOKEN"] = "gitee_from_env"
    try:
        with patch("agent.core.credentials.read", return_value=None) as read_credential:
            require(resolve_github_token() is None, "Token 解析不应读取环境变量")
            read_credential.assert_called_once_with("ARH/github")
        transport = FakeTransport(lambda request: route_context(request))
        result = GitHubClient(token=None, transport=transport).pull_request_context(OWNER, REPO, 7)
        blob = json.dumps(result, ensure_ascii=False)
        require("ghp_from_env" not in blob and "gitee_from_env" not in blob, blob)
        require(all("Authorization" not in call.headers for call in transport.calls), transport.calls[0].headers)
        require(all("ghp_from_env" not in call.url for call in transport.calls), "Token 不能出现在 URL 中")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_error_classification() -> None:
    cases = [
        (401, {"message": f"Bad credentials {TOKEN}"}, {}, "github_permission_denied"),
        (403, {"message": "Resource not accessible"}, {"X-RateLimit-Remaining": "50"}, "github_permission_denied"),
        (403, {"message": "API rate limit exceeded"}, {"X-RateLimit-Remaining": "0"}, "github_rate_limited"),
        (429, {"message": "secondary rate limit"}, {}, "github_rate_limited"),
        (404, {"message": "Not Found"}, {}, "not_found"),
    ]
    for status, payload, headers, code in cases:
        transport = FakeTransport(lambda request, payload=payload, status=status, headers=headers: json_result(status, payload, headers))
        result = GitHubClient(token=TOKEN, transport=transport).pull_request_context(OWNER, REPO, 7)
        require(result["ok"] is False and result["code"] == code, result)
        require(result["result_unknown"] is False, result)
        require(TOKEN not in result["error"], f"错误文本泄露 Token：{result}")
        require(len(transport.calls) == 1, "失败后不应继续翻页")
        require(transport.calls[0].headers.get("Authorization") == f"Bearer {TOKEN}", "已提供 Token 时应放在 Authorization")


def test_pagination_limit_and_origin() -> None:
    limits = GitHubLimits(per_page=2, max_commits=3, max_files=10, max_comments=10, max_pages=5)

    def handler(request: HTTPCall) -> HTTPResult:
        path = path_of(request.url)
        if path.endswith("/commits"):
            page = int(query_of(request.url).get("page", ["1"])[0])
            require(page < 3, "达到总量上限后不能继续请求下一页")
            headers = {"Link": f'<https://api.github.com/repos/{OWNER}/{REPO}/pulls/7/commits?page={page + 1}>; rel="next"'}
            return json_result(200, [{"sha": f"c{page}a", "commit": {"message": "a"}}, {"sha": f"c{page}b", "commit": {"message": "b"}}], headers)
        return route_context(request)

    transport = FakeTransport(handler)
    result = GitHubClient(token=None, transport=transport, limits=limits).pull_request_context(OWNER, REPO, 7)
    require(result["ok"] is True, result)
    require(result["commits"]["truncated"] is True, result)
    require(result["commits"]["truncation_reason"] == "已达到总量上限", result)
    require(result["commits"]["total_fetched"] == 3, result)
    require(all("page=3" not in call.url for call in transport.calls), [call.url for call in transport.calls])

    rejected = [
        "https://evil.example/steal",
        "http://api.github.com/repos/octocat/hello-world/issues/7/comments?page=2",
        "https://api.github.com.evil.com/repos/octocat/hello-world/issues/7/comments?page=2",
        "https://user:ghp_x@api.github.com/repos/octocat/hello-world/issues/7/comments?page=2",
    ]
    for link in rejected:
        def comment_handler(request: HTTPCall, link=link) -> HTTPResult:
            if path_of(request.url).endswith("/comments"):
                return json_result(200, [{"id": 1, "body": "ok", "user": {"login": "ada"}}], {"Link": f'<{link}>; rel="next"'})
            return route_context(request)

        transport = FakeTransport(comment_handler)
        result = GitHubClient(token=None, transport=transport).pull_request_context(OWNER, REPO, 7)
        require(result["ok"] is True, result)
        require(result["comments"]["truncated"] is True, result)
        require(result["comments"]["truncation_reason"] == "分页链接来源不被允许", result)
        require(all(link not in call.url and "evil" not in call.url for call in transport.calls), [call.url for call in transport.calls])


def test_missing_and_truncated_patch() -> None:
    limits = GitHubLimits(max_patch_chars=8)
    files = [
        {"filename": "binary.bin", "status": "added", "additions": 0, "deletions": 0, "changes": 0},
        {"filename": "empty.py", "status": "modified", "patch": None},
        {"filename": "long.py", "status": "modified", "patch": "@@ hello world"},
    ]
    transport = FakeTransport(lambda request: route_context(request, files=files))
    result = GitHubClient(token=None, transport=transport, limits=limits).pull_request_context(OWNER, REPO, 7)
    items = result["files"]["items"]
    require(result["ok"] is True, result)
    require(items[0]["patch_missing"] is True and items[0]["patch"] is None, items[0])
    require(items[1]["patch_missing"] is True, items[1])
    require(items[2]["patch_missing"] is False and items[2]["patch_truncated"] is True, items[2])
    require(result["files"]["missing_patch_count"] == 2, result["files"])
    require(len(items[2]["patch"]) <= 8, items[2]["patch"])


def test_default_branch_and_reuse() -> None:
    def create_handler(request: HTTPCall) -> HTTPResult:
        path = path_of(request.url)
        if request.method == "GET" and path == f"/repos/{OWNER}/{REPO}":
            return json_result(200, {"default_branch": "trunk"})
        if request.method == "GET" and path == f"/repos/{OWNER}/{REPO}/pulls":
            require(query_of(request.url)["base"] == ["trunk"], request.url)
            require(query_of(request.url)["head"] == [f"{OWNER}:feature"], request.url)
            require(query_of(request.url)["state"] == ["open"], request.url)
            return json_result(200, [])
        if request.method == "POST" and path == f"/repos/{OWNER}/{REPO}/pulls":
            require(request.json_body == {
                "title": "Add greeting",
                "head": "feature",
                "base": "trunk",
                "body": "Explain the real change",
            }, request.json_body)
            return json_result(201, pull_payload(number=8, base="trunk"))
        raise AssertionError(f"意外请求：{request.method} {request.url}")

    transport = FakeTransport(create_handler)
    created = GitHubClient(token=TOKEN, transport=transport).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change"
    )
    require(created["ok"] is True and created["reused"] is False, created)
    require(created["number"] == 8 and created["base"] == "trunk", created)
    require(len(posts(transport)) == 1, "创建只能发送一次写请求")

    missing = FakeTransport(lambda request: json_result(200, {"name": REPO}))
    missing_result = GitHubClient(token=TOKEN, transport=missing).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change"
    )
    require(missing_result["code"] == "github_unavailable", missing_result)
    require(posts(missing) == [], "没有默认分支时不能创建")

    def reuse_handler(request: HTTPCall) -> HTTPResult:
        require(request.method == "GET", "复用已有 PR 时不能创建")
        require(query_of(request.url)["head"] == ["other:feature"], request.url)
        return json_result(200, [pull_payload(number=4, head="other:feature", base="develop", owner="other")])

    reuse_transport = FakeTransport(reuse_handler)
    reused = GitHubClient(token=TOKEN, transport=reuse_transport).open_pull_request(
        OWNER, REPO, "other:feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(reused["ok"] is True and reused["reused"] is True and reused["number"] == 4, reused)
    require(posts(reuse_transport) == [], posts(reuse_transport))


def test_truncated_open_list_does_not_create() -> None:
    limits = GitHubLimits(per_page=1, max_open_pulls=1)

    def handler(request: HTTPCall) -> HTTPResult:
        require(request.method == "GET", "列表被截断时不能创建")
        headers = {"Link": f'<https://api.github.com/repos/{OWNER}/{REPO}/pulls?page=2>; rel="next"'}
        return json_result(200, [pull_payload(head="unrelated", base="develop")], headers)

    transport = FakeTransport(handler)
    result = GitHubClient(token=TOKEN, transport=transport, limits=limits).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(result["code"] == "github_list_truncated", result)
    require(result["result_unknown"] is False, result)
    require(posts(transport) == [], posts(transport))


def test_validation_failure_reuses_without_repost() -> None:
    gets = {"count": 0}

    def handler(request: HTTPCall):
        if request.method == "POST":
            return json_result(422, {"message": "Validation Failed", "errors": [{"message": "A pull request already exists"}]})
        gets["count"] += 1
        if gets["count"] == 1:
            return json_result(200, [])
        return json_result(200, [pull_payload(number=11)])

    transport = FakeTransport(handler)
    result = GitHubClient(token=TOKEN, transport=transport).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(result["ok"] is True and result["reused"] is True and result["number"] == 11, result)
    require(len(posts(transport)) == 1, [call.method for call in transport.calls])

    def still_missing(request: HTTPCall):
        if request.method == "POST":
            return json_result(422, {"message": "Validation Failed", "errors": [{"message": "head invalid"}]})
        return json_result(200, [])

    failed_transport = FakeTransport(still_missing)
    failed = GitHubClient(token=TOKEN, transport=failed_transport).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(failed["code"] == "github_validation_failed", failed)
    require(failed["result_unknown"] is False, failed)
    require(len(posts(failed_transport)) == 1, "校验失败后不能重发写请求")


def test_write_loss_is_unknown_and_not_retried() -> None:
    def handler(request: HTTPCall):
        if request.method == "POST":
            raise ResponseLost("socket timed out")
        return json_result(200, [])

    transport = FakeTransport(handler)
    result = GitHubClient(token=TOKEN, transport=transport).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(result["code"] == "github_result_unknown" and result["result_unknown"] is True, result)
    require("不会自动重发" in result["error"], result)
    require(len(posts(transport)) == 1, [call.method for call in transport.calls])

    def lost_then_visible(request: HTTPCall):
        if request.method == "POST":
            raise ResponseLost("connection dropped")
        if not hasattr(lost_then_visible, "gets"):
            lost_then_visible.gets = 0
        lost_then_visible.gets += 1
        if lost_then_visible.gets == 1:
            return json_result(200, [])
        return json_result(200, [pull_payload(number=15)])

    lookup_transport = FakeTransport(lost_then_visible)
    lookup = GitHubClient(token=TOKEN, transport=lookup_transport).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(lookup["result_unknown"] is True and lookup["ok"] is False, lookup)
    require(lookup["existing_pull_request"]["number"] == 15, lookup)
    require(len(posts(lookup_transport)) == 1, "查询已有 PR 不能变成第二次创建")

    redirect_calls = {"posts": 0}

    def redirect_handler(request: HTTPCall):
        if request.method == "POST":
            redirect_calls["posts"] += 1
            return HTTPResult(302, {"Location": f"https://api.github.com/repos/{OWNER}/{REPO}/pulls/9"}, "", request.url)
        return json_result(200, [])

    redirected = FakeTransport(redirect_handler)
    redirect_result = GitHubClient(token=TOKEN, transport=redirected).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(redirect_result["result_unknown"] is True, redirect_result)
    require(redirect_calls["posts"] == 1, "写请求的重定向不能被重新提交")

    gateway = FakeTransport(lambda request: empty_result(502) if request.method == "POST" else json_result(200, []))
    gateway_result = GitHubClient(token=TOKEN, transport=gateway).open_pull_request(
        OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop"
    )
    require(gateway_result["code"] == "github_result_unknown", gateway_result)
    require(len(posts(gateway)) == 1, posts(gateway))


def test_comment_path_no_dedup_and_loss() -> None:
    bodies = {"count": 0}

    def handler(request: HTTPCall) -> HTTPResult:
        require(request.method == "POST", request.method)
        require(path_of(request.url) == f"/repos/{OWNER}/{REPO}/issues/12/comments", request.url)
        require("/pulls/12/comments" not in request.url, request.url)
        require(request.json_body == {"body": "同一段评论"}, request.json_body)
        bodies["count"] += 1
        return json_result(201, {
            "id": 500 + bodies["count"],
            "html_url": f"https://github.com/{OWNER}/{REPO}/issues/12#issuecomment-{500 + bodies['count']}",
            "body": "同一段评论",
        })

    transport = FakeTransport(handler)
    client = GitHubClient(token=TOKEN, transport=transport)
    first = client.publish_comment(OWNER, REPO, 12, "同一段评论")
    second = client.publish_comment(OWNER, REPO, 12, "同一段评论")
    require(first["ok"] is True and second["ok"] is True, (first, second))
    require(first["id"] == 501 and second["id"] == 502, (first, second))
    require(len(posts(transport)) == 2, "相同正文也不能合并或省掉第二次评论")
    require(all(call.method == "POST" for call in transport.calls), "评论前不能靠读取旧评论去重")

    lost = FakeTransport(lambda request: (_ for _ in ()).throw(ResponseLost("timed out")))
    lost_result = GitHubClient(token=TOKEN, transport=lost).publish_comment(OWNER, REPO, 12, "同一段评论")
    require(lost_result["code"] == "github_result_unknown" and lost_result["result_unknown"] is True, lost_result)
    require(len(lost.calls) == 1, lost.calls)

    missing_token = FakeTransport(lambda request: (_ for _ in ()).throw(AssertionError("没有 Token 时不能发评论")))
    denied = GitHubClient(token=None, transport=missing_token).publish_comment(OWNER, REPO, 12, "同一段评论")
    require(denied["code"] == "github_not_configured" and denied["result_unknown"] is False, denied)
    require(missing_token.calls == [], missing_token.calls)


def test_invalid_input_and_cancel_do_not_send() -> None:
    transport = FakeTransport(lambda request: (_ for _ in ()).throw(AssertionError(request.url)))
    client = GitHubClient(token=TOKEN, transport=transport, is_cancelled=lambda: False)
    invalid = client.open_pull_request("../evil", REPO, "feature", "Add greeting", "Explain the real change", base="develop")
    blank = client.publish_comment(OWNER, REPO, 0, "   ")
    require(invalid["code"] == "invalid_request", invalid)
    require(blank["code"] == "invalid_request", blank)
    require(transport.calls == [], transport.calls)

    cancelled = GitHubClient(token=TOKEN, transport=transport, is_cancelled=lambda: True)
    stopped = cancelled.open_pull_request(OWNER, REPO, "feature", "Add greeting", "Explain the real change", base="develop")
    require(stopped["code"] == "cancelled" and stopped["result_unknown"] is False, stopped)
    require(transport.calls == [], "取消发生在发送前时不能把结果标成未知")


def _tool_names(tools: list[object]) -> set[str]:
    return {str(getattr(tool, "name", "")) for tool in tools}


def test_read_tool_is_visible_and_writes_stay_closed() -> None:
    write_names = {"open_github_pull_request", "publish_github_pr_comment"}
    require("get_github_pull_request_context" in tools_module.__all__, tools_module.__all__)
    require(write_names.isdisjoint(tools_module.__all__), tools_module.__all__)
    server_source = (PROJECT_ROOT / "agent" / "server.py").read_text(encoding="utf-8")
    for name in write_names:
        require(name not in server_source, f"{name} 不能直接写进 Agent 装配")

    from agent.server import general_purpose_tools, main_agent_tools, reviewer_agent_tools

    for label, tools in (
        ("main", main_agent_tools()),
        ("reviewer", reviewer_agent_tools()),
        ("general", general_purpose_tools()),
    ):
        names = _tool_names(tools)
        require("get_github_pull_request_context" in names, f"{label} 应能读取 PR：{names}")
        require(write_names.isdisjoint(names), f"{label} 在没有授权记录时不能看到写工具：{names}")

    blocked = open_github_pull_request.invoke({
        "owner": OWNER,
        "repo": REPO,
        "head": "feature",
        "title": "Add greeting",
        "body": "Explain the real change",
        "base": "develop",
    })
    comment_blocked = publish_github_pr_comment.invoke({
        "owner": OWNER,
        "repo": REPO,
        "number": 12,
        "body": "同一段评论",
    })
    require(blocked["code"] == "not_implemented" and blocked["result_unknown"] is False, blocked)
    require(comment_blocked["code"] == "not_implemented", comment_blocked)

    transport = FakeTransport(lambda request: route_context(request))
    set_github_client_factory(lambda: GitHubClient(token=None, transport=transport))
    try:
        read = get_github_pull_request_context.invoke({"owner": OWNER, "repo": REPO, "number": 7})
    finally:
        set_github_client_factory(None)
    require(read["ok"] is True and read["number"] == 7, read)
    require(all("Authorization" not in call.headers for call in transport.calls), "无 Token 时读取仍然匿名")

    from agent.core.run_permissions import github_grant, requested_publication

    for verb in ("创建", "新建", "发起", "发布"):
        publication = requested_publication(f"请{verb} PR {OWNER}/{REPO}")
        require(publication is not None and publication.action == "open_github_pull_request", verb)
    publication = requested_publication(f"发表 PR 评论 https://github.com/{OWNER}/{REPO}/pull/12：已完成检查")
    require(publication is not None and publication.action == "publish_github_pr_comment" and publication.number == 12,
            publication)

    create_transport = FakeTransport(lambda request: json_result(201, pull_payload(number=21)) if request.method == "POST" else json_result(200, []))
    set_github_client_factory(lambda: GitHubClient(token=TOKEN, transport=create_transport))
    grant = github_grant.set(requested_publication(f"请创建 PR {OWNER}/{REPO}"))
    try:
        main_names = _tool_names(main_agent_tools())
        reviewer_names = _tool_names(reviewer_agent_tools())
        general_names = _tool_names(general_purpose_tools())
        require("open_github_pull_request" in main_names, main_names)
        require("publish_github_pr_comment" not in main_names, main_names)
        require(write_names.isdisjoint(reviewer_names), reviewer_names)
        require(write_names.isdisjoint(_tool_names(main_agent_tools(task_kind="review"))), "主 Agent 审查不得暴露写工具")
        require(write_names.isdisjoint(general_names), general_names)
        opened = open_github_pull_request.invoke({
            "owner": OWNER,
            "repo": REPO,
            "head": "feature",
            "title": "Add greeting",
            "body": "Explain the real change",
            "base": "develop",
        })
        still_blocked = publish_github_pr_comment.invoke({
            "owner": OWNER,
            "repo": REPO,
            "number": 12,
            "body": "同一段评论",
        })
        wrong_repo = open_github_pull_request.invoke({
            "owner": OWNER, "repo": "unrelated", "head": "feature",
            "title": "Add greeting", "body": "Explain the real change",
        })
    finally:
        github_grant.reset(grant)
        set_github_client_factory(None)
    require(opened["ok"] is True and opened["number"] == 21, opened)
    require(len(posts(create_transport)) == 1, posts(create_transport))
    require(still_blocked["code"] == "not_implemented", still_blocked)
    require(wrong_repo["code"] == "not_implemented", wrong_repo)
    coding_prompt = __import__("agent.prompt", fromlist=["get_system_prompt"]).get_system_prompt("coding")
    require("get_github_pull_request_context" in coding_prompt, "编码提示应说明可以读取 PR")
    require("不要创建或评论 Pull Request" in coding_prompt, coding_prompt)


def main() -> None:
    tests = [
        test_public_context_without_token,
        test_env_token_is_ignored,
        test_error_classification,
        test_pagination_limit_and_origin,
        test_missing_and_truncated_patch,
        test_default_branch_and_reuse,
        test_truncated_open_list_does_not_create,
        test_validation_failure_reuses_without_repost,
        test_write_loss_is_unknown_and_not_retried,
        test_comment_path_no_dedup_and_loss,
        test_invalid_input_and_cancel_do_not_send,
        test_read_tool_is_visible_and_writes_stay_closed,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"github tools verification passed ({len(tests)} checks)")


if __name__ == "__main__":
    main()
