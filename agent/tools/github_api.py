"""GitHub.com REST 客户端。

只访问 `https://api.github.com`。三个能力是：读取 Pull Request 上下文、
创建 Pull Request、给 PR 会话发一条普通评论。普通评论走 issue comments，
不是逐行 review comment。

写请求失败后不自动重发。超时、断线或写请求得到无法确认的重定向时，
结果标记为 `result_unknown`。Token 由调用方传入，本模块不读环境变量。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode, urljoin, urlsplit

import requests


API_ROOT = "https://api.github.com"
API_VERSION = "2022-11-28"
DEFAULT_TIMEOUT_SECONDS = 20.0

_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_LINK_RE = re.compile(r"<([^>]+)>\s*;\s*rel=\"([^\"]+)\"", re.IGNORECASE)


class RequestNotSent(Exception):
    """请求在离开本机前被拒绝。"""


class ResponseLost(Exception):
    """请求已经发出，但没有收到完整响应。"""


class GitHubAPIError(Exception):
    """可返回给模型和验证脚本的 GitHub 协议错误。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        result_unknown: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.result_unknown = result_unknown
        self.details = details


@dataclass(frozen=True)
class HTTPCall:
    method: str
    url: str
    headers: dict[str, str]
    json_body: dict[str, Any] | None
    timeout: float


@dataclass(frozen=True)
class HTTPResult:
    status_code: int
    headers: Mapping[str, str]
    text: str
    url: str


@dataclass(frozen=True)
class GitHubLimits:
    """单次工具调用的分页和正文上限。超过上限时保留已读内容并标记截断。"""

    per_page: int = 100
    max_commits: int = 100
    max_files: int = 100
    max_comments: int = 100
    max_open_pulls: int = 100
    max_patch_chars: int = 12000
    max_commit_message_chars: int = 2000
    max_comment_chars: int = 4000
    max_pages: int = 10


class HTTPTransport(Protocol):
    def send(self, request: HTTPCall) -> HTTPResult:
        """发送一次 HTTP 调用。未发出时抛 RequestNotSent，发出后丢响应时抛 ResponseLost。"""


class RequestsTransport:
    """固定不跟随重定向的 requests 传输。调用方决定是否允许下一次读取。"""

    def send(self, request: HTTPCall) -> HTTPResult:
        if not is_github_api_url(request.url):
            raise RequestNotSent("只允许访问 https://api.github.com。")
        try:
            response = requests.request(
                request.method,
                request.url,
                headers=request.headers,
                json=request.json_body,
                timeout=request.timeout,
                allow_redirects=False,
            )
        except (requests.Timeout, requests.ConnectionError, requests.RequestException) as exc:
            raise ResponseLost("没有收到完整的 GitHub 响应。") from exc
        return HTTPResult(
            status_code=response.status_code,
            headers={str(key): str(value) for key, value in response.headers.items()},
            text=response.text,
            url=str(response.url),
        )


def is_github_api_url(url: str) -> bool:
    """只接受 https://api.github.com，拒绝其它主机、明文协议和夹带的账号。"""

    parsed = urlsplit(url)
    if parsed.scheme != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if (parsed.hostname or "").lower() != "api.github.com":
        return False
    if parsed.port not in (None, 443):
        return False
    return True


def build_github_url(path_or_url: str, params: Mapping[str, Any] | None = None) -> str:
    if path_or_url.startswith("https://") or path_or_url.startswith("http://"):
        url = path_or_url
    else:
        if not path_or_url.startswith("/") or ".." in path_or_url:
            raise GitHubAPIError("github_invalid_target", "GitHub 路径无效。")
        url = API_ROOT + path_or_url
    if not is_github_api_url(url):
        raise GitHubAPIError("github_invalid_target", "只允许访问 https://api.github.com。")
    if not params:
        return url
    pairs = [(key, str(value)) for key, value in params.items() if value is not None]
    if not pairs:
        return url
    query = urlencode(pairs)
    separator = "&" if urlsplit(url).query else "?"
    return url + separator + query


def _next_link(headers: Mapping[str, str], current_url: str) -> str | None:
    raw = headers.get("link")
    if not raw:
        return None
    for match in _LINK_RE.finditer(raw):
        if match.group(2).lower() != "next":
            continue
        return urljoin(current_url, match.group(1).strip())
    return None


def _parse_json(text: str) -> Any:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _github_message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return "GitHub 请求失败。"
    parts: list[str] = []
    message = payload.get("message")
    if isinstance(message, str) and message.strip():
        parts.append(message.strip())
    errors = payload.get("errors")
    if isinstance(errors, list):
        for item in errors:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                detail = item.get("message")
                if isinstance(detail, str) and detail.strip():
                    parts.append(detail.strip())
    if not parts:
        return "GitHub 请求失败。"
    return "；".join(parts)[:500]


def _is_rate_limited(status: int, headers: Mapping[str, str], message: str) -> bool:
    if status == 429:
        return True
    if status != 403:
        return False
    if headers.get("x-ratelimit-remaining") == "0":
        return True
    lowered = message.lower()
    return "rate limit" in lowered or "secondary rate" in lowered


def _validate_owner(owner: str) -> str:
    if not isinstance(owner, str) or not _OWNER_RE.fullmatch(owner):
        raise GitHubAPIError("invalid_request", "owner 必须是 GitHub 用户名或组织名。")
    return owner


def _validate_repo(repo: str) -> str:
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo) or repo in {".", ".."} or ".." in repo:
        raise GitHubAPIError("invalid_request", "repo 必须是单个仓库名。")
    return repo


def _validate_ref(value: str, field: str) -> str:
    if not isinstance(value, str):
        raise GitHubAPIError("invalid_request", f"{field} 无效。")
    text = value.strip()
    if (
        not text
        or len(text) > 255
        or any(char.isspace() or ord(char) < 32 for char in text)
        or ".." in text
        or "\\" in text
        or "@{" in text
        or text.startswith("/")
        or text.endswith("/")
        or text.endswith(".lock")
    ):
        raise GitHubAPIError("invalid_request", f"{field} 无效。")
    return text


def _validate_head(head: str) -> str:
    if not isinstance(head, str):
        raise GitHubAPIError("invalid_request", "head 无效。")
    text = head.strip()
    if ":" in text:
        user, ref = text.split(":", 1)
        if not _OWNER_RE.fullmatch(user):
            raise GitHubAPIError("invalid_request", "head 中的所有者无效。")
        return f"{user}:{_validate_ref(ref, 'head')}"
    return _validate_ref(text, "head")


def _validate_number(number: object) -> int:
    if isinstance(number, str) and number.isascii() and number.isdigit():
        number = int(number)
    if isinstance(number, bool) or not isinstance(number, int) or number < 1 or number > 1_000_000_000:
        raise GitHubAPIError("invalid_request", "PR 编号必须是正整数。")
    return number


def _validate_text(value: object, field: str, *, max_chars: int) -> str:
    if not isinstance(value, str):
        raise GitHubAPIError("invalid_request", f"{field} 不能为空。")
    text = value.strip()
    if not text:
        raise GitHubAPIError("invalid_request", f"{field} 不能为空。")
    if len(text) > max_chars:
        raise GitHubAPIError("invalid_request", f"{field} 超过长度上限。")
    return text


def _split_head(head: str) -> tuple[str | None, str]:
    if ":" in head:
        user, ref = head.split(":", 1)
        return user, ref
    return None, head


def _clip(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip(), True


def _same_pull(pr: Mapping[str, Any], head: str, base: str) -> bool:
    head_obj = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    base_obj = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    user, ref = _split_head(head)
    if head_obj.get("ref") != ref or base_obj.get("ref") != base:
        return False
    if user is None:
        return True
    repo = head_obj.get("repo") if isinstance(head_obj.get("repo"), dict) else {}
    owner = repo.get("owner") if isinstance(repo.get("owner"), dict) else {}
    login = owner.get("login")
    if isinstance(login, str) and login.casefold() == user.casefold():
        return True
    label = head_obj.get("label")
    return isinstance(label, str) and label.casefold() == f"{user}:{ref}".casefold()


class GitHubClient:
    """一次工具调用使用的 GitHub 客户端。transport 可替换为假 HTTP。"""

    def __init__(
        self,
        *,
        token: str | None = None,
        transport: HTTPTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        limits: GitHubLimits | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> None:
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= float(timeout) <= 60:
            raise ValueError("GitHub 超时时间必须在 1 到 60 秒之间。")
        self._token = _clean_token(token)
        self._transport = transport or RequestsTransport()
        self._timeout = float(timeout)
        self._limits = _validate_limits(limits or GitHubLimits())
        self._is_cancelled = is_cancelled

    def pull_request_context(self, owner: str, repo: str, number: object) -> dict[str, Any]:
        """读取 PR 元信息、提交、变更文件和普通评论。没有 Token 时匿名读取。"""

        try:
            owner = _validate_owner(owner)
            repo = _validate_repo(repo)
            number = _validate_number(number)
            self._raise_if_cancelled(write_dispatched=False)
            status, headers, payload, _url = self._send(
                "GET",
                f"/repos/{owner}/{repo}/pulls/{number}",
                write=False,
            )
            self._ensure_ok(status, headers, payload)
            if not isinstance(payload, dict):
                raise GitHubAPIError("github_unavailable", "Pull Request 响应无法解析。", status_code=status)
            commits, commit_meta = self._collect(
                f"/repos/{owner}/{repo}/pulls/{number}/commits",
                max_items=self._limits.max_commits,
            )
            files, file_meta = self._collect(
                f"/repos/{owner}/{repo}/pulls/{number}/files",
                max_items=self._limits.max_files,
            )
            comments, comment_meta = self._collect(
                f"/repos/{owner}/{repo}/issues/{number}/comments",
                max_items=self._limits.max_comments,
            )
            file_items = [self._file_item(item) for item in files if isinstance(item, dict)]
            return {
                "ok": True,
                "result_unknown": False,
                "owner": owner,
                "repo": repo,
                "number": number,
                "pull_request": _summarize_pr(payload),
                "commits": {
                    **commit_meta,
                    "items": [self._commit_item(item) for item in commits if isinstance(item, dict)],
                },
                "files": {
                    **file_meta,
                    "items": file_items,
                    "missing_patch_count": sum(1 for item in file_items if item["patch_missing"]),
                    "truncated_patch_count": sum(1 for item in file_items if item["patch_truncated"]),
                },
                "comments": {
                    **comment_meta,
                    "items": [self._comment_item(item) for item in comments if isinstance(item, dict)],
                },
            }
        except GitHubAPIError as exc:
            return self._error(exc)

    def open_pull_request(
        self,
        owner: str,
        repo: str,
        head: str,
        title: str,
        body: str,
        base: str | None = None,
    ) -> dict[str, Any]:
        """创建 PR。已有相同 head/base 的开放 PR 时直接复用，不自动 commit 或 push。"""

        try:
            owner = _validate_owner(owner)
            repo = _validate_repo(repo)
            head = _validate_head(head)
            title = _validate_text(title, "标题", max_chars=1024)
            body = _validate_text(body, "正文", max_chars=65536)
            self._raise_if_cancelled(write_dispatched=False)
            if not self._token:
                raise GitHubAPIError("github_not_configured", "没有配置 GitHub Token，不能创建 Pull Request。")
            base = self._resolve_base(owner, repo, base)
            match, meta = self._find_open_pull(owner, repo, head, base)
            if match is not None:
                return _created_pr(match, reused=True, head=head, base=base)
            if meta["truncated"]:
                raise GitHubAPIError(
                    "github_list_truncated",
                    "开放 Pull Request 列表超过读取上限，不能确认是否已经存在。没有创建新的 Pull Request。",
                )
            try:
                status, headers, payload, _url = self._send(
                    "POST",
                    f"/repos/{owner}/{repo}/pulls",
                    json_body={"title": title, "head": head, "base": base, "body": body},
                    write=True,
                )
            except GitHubAPIError as exc:
                if exc.result_unknown:
                    found = self._find_open_quietly(owner, repo, head, base)
                    if found is not None:
                        exc.details = {"existing_pull_request": _summarize_pr(found)}
                raise
            if status == 422:
                found = self._find_open_quietly(owner, repo, head, base)
                if found is not None:
                    return _created_pr(
                        found,
                        reused=True,
                        head=head,
                        base=base,
                        note="创建请求返回校验错误，已复用同 head/base 的开放 Pull Request。",
                    )
                raise _status_error(status, headers, payload, write=True)
            if status not in {200, 201}:
                raise _status_error(status, headers, payload, write=True)
            return _created_pr(payload, reused=False, head=head, base=base)
        except GitHubAPIError as exc:
            return self._error(exc)

    def publish_comment(self, owner: str, repo: str, number: object, body: str) -> dict[str, Any]:
        """发布一条 PR 普通评论。不按正文去重，也不发逐行审查评论。"""

        try:
            owner = _validate_owner(owner)
            repo = _validate_repo(repo)
            number = _validate_number(number)
            body = _validate_text(body, "评论正文", max_chars=65536)
            self._raise_if_cancelled(write_dispatched=False)
            if not self._token:
                raise GitHubAPIError("github_not_configured", "没有配置 GitHub Token，不能发布评论。")
            status, headers, payload, _url = self._send(
                "POST",
                f"/repos/{owner}/{repo}/issues/{number}/comments",
                json_body={"body": body},
                write=True,
            )
            if status not in {200, 201}:
                raise _status_error(status, headers, payload, write=True)
            if not isinstance(payload, dict) or not isinstance(payload.get("id"), int) or isinstance(payload.get("id"), bool):
                raise GitHubAPIError(
                    "github_result_unknown",
                    "GitHub 已接受评论请求，但响应里没有评论 ID。不会自动重发。",
                    status_code=status,
                    result_unknown=True,
                )
            return {
                "ok": True,
                "result_unknown": False,
                "id": payload["id"],
                "html_url": payload.get("html_url") if isinstance(payload.get("html_url"), str) else None,
                "owner": owner,
                "repo": repo,
                "number": number,
            }
        except GitHubAPIError as exc:
            return self._error(exc)

    def _resolve_base(self, owner: str, repo: str, base: str | None) -> str:
        if isinstance(base, str) and base.strip():
            return _validate_ref(base, "base")
        status, headers, payload, _url = self._send("GET", f"/repos/{owner}/{repo}", write=False)
        self._ensure_ok(status, headers, payload)
        default_branch = payload.get("default_branch") if isinstance(payload, dict) else None
        if not isinstance(default_branch, str) or not default_branch.strip():
            raise GitHubAPIError("github_unavailable", "仓库响应没有默认分支，没有创建 Pull Request。")
        return _validate_ref(default_branch, "默认分支")

    def _find_open_pull(
        self,
        owner: str,
        repo: str,
        head: str,
        base: str,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        user, _ref = _split_head(head)
        head_query = head if user else f"{owner}:{head}"
        items, meta = self._collect(
            f"/repos/{owner}/{repo}/pulls",
            params={"state": "open", "head": head_query, "base": base},
            max_items=self._limits.max_open_pulls,
        )
        for item in items:
            if isinstance(item, dict) and _same_pull(item, head, base):
                return item, meta
        return None, meta

    def _find_open_quietly(self, owner: str, repo: str, head: str, base: str) -> dict[str, Any] | None:
        try:
            match, _meta = self._find_open_pull(owner, repo, head, base)
        except GitHubAPIError:
            return None
        return match

    def _collect(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_items: int,
    ) -> tuple[list[Any], dict[str, Any]]:
        url: str | None = build_github_url(path, {**(params or {}), "per_page": self._limits.per_page})
        items: list[Any] = []
        pages = 0
        truncated = False
        reason: str | None = None
        while url:
            if pages >= self._limits.max_pages:
                truncated = True
                reason = "已达到分页页数上限"
                break
            pages += 1
            status, headers, payload, final_url = self._send("GET", url, write=False)
            self._ensure_ok(status, headers, payload)
            if not isinstance(payload, list):
                raise GitHubAPIError("github_unavailable", "GitHub 列表响应不是数组。", status_code=status)
            items.extend(payload)
            nxt = _next_link(headers, final_url)
            if nxt and not is_github_api_url(nxt):
                truncated = True
                reason = "分页链接来源不被允许"
                break
            if nxt == url:
                truncated = True
                reason = "分页链接没有前进"
                break
            if len(items) >= max_items:
                if nxt:
                    truncated = True
                    reason = "已达到总量上限"
                items = items[:max_items]
                break
            url = nxt
        return items, {
            "truncated": truncated,
            "truncation_reason": reason,
            "total_fetched": len(items),
        }

    def _send(
        self,
        method: str,
        path_or_url: str,
        *,
        json_body: dict[str, Any] | None = None,
        write: bool,
    ) -> tuple[int, dict[str, str], Any, str]:
        url = path_or_url if path_or_url.startswith("https://") or path_or_url.startswith("http://") else build_github_url(path_or_url)
        if not is_github_api_url(url):
            raise GitHubAPIError("github_invalid_target", "只允许访问 https://api.github.com。")
        redirects = 0
        current_method = method.upper()
        current_url = url
        current_body = json_body
        while True:
            self._raise_if_cancelled(write_dispatched=False)
            call = HTTPCall(
                method=current_method,
                url=current_url,
                headers=self._headers(),
                json_body=current_body if current_method != "GET" else None,
                timeout=self._timeout,
            )
            try:
                result = self._transport.send(call)
            except RequestNotSent as exc:
                raise GitHubAPIError("github_invalid_target", self._mask(str(exc))) from exc
            except ResponseLost as exc:
                if write:
                    raise GitHubAPIError(
                        "github_result_unknown",
                        "写请求已发出，但没有收到完整响应。不能确认 GitHub 是否已执行，不会自动重发。",
                        result_unknown=True,
                    ) from exc
                raise GitHubAPIError("github_unavailable", "读取 GitHub 时没有收到完整响应。") from exc
            headers = {str(key).lower(): str(value) for key, value in result.headers.items()}
            if result.status_code in {301, 302, 303, 307, 308}:
                if write:
                    raise GitHubAPIError(
                        "github_result_unknown",
                        "GitHub 写请求返回重定向。不能确认是否已执行，不会跟随重定向重发。",
                        status_code=result.status_code,
                        result_unknown=True,
                    )
                location = headers.get("location")
                target = urljoin(current_url, location) if location else ""
                if not target or not is_github_api_url(target):
                    raise GitHubAPIError("github_invalid_target", "GitHub 读取返回了不允许的重定向。", status_code=result.status_code)
                redirects += 1
                if redirects > 3:
                    raise GitHubAPIError("github_unavailable", "GitHub 重定向次数过多。", status_code=result.status_code)
                current_url = target
                if result.status_code in {301, 302, 303}:
                    current_method = "GET"
                    current_body = None
                continue
            return result.status_code, headers, _parse_json(result.text), current_url

    def _ensure_ok(self, status: int, headers: Mapping[str, str], payload: Any) -> None:
        if 200 <= status < 300:
            return
        raise _status_error(status, headers, payload, write=False)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "ARH",
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _raise_if_cancelled(self, *, write_dispatched: bool) -> None:
        if self._is_cancelled is None or not self._is_cancelled():
            return
        if write_dispatched:
            raise GitHubAPIError(
                "github_result_unknown",
                "写请求发出后运行被取消，不能确认 GitHub 是否已执行。不会自动重发。",
                result_unknown=True,
            )
        raise GitHubAPIError("cancelled", "请求已取消，尚未发送到 GitHub。")

    def _file_item(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        patch = raw.get("patch")
        missing = not isinstance(patch, str) or patch == ""
        truncated = False
        if isinstance(patch, str) and patch:
            patch, truncated = _clip(patch, self._limits.max_patch_chars)
        item = {
            "filename": raw.get("filename"),
            "status": raw.get("status"),
            "additions": raw.get("additions"),
            "deletions": raw.get("deletions"),
            "changes": raw.get("changes"),
            "patch": None if missing else patch,
            "patch_missing": missing,
            "patch_truncated": truncated,
        }
        previous = raw.get("previous_filename")
        if isinstance(previous, str) and previous:
            item["previous_filename"] = previous
        return item

    def _commit_item(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        commit = raw.get("commit") if isinstance(raw.get("commit"), dict) else {}
        author = commit.get("author") if isinstance(commit.get("author"), dict) else {}
        user = raw.get("author") if isinstance(raw.get("author"), dict) else {}
        message = commit.get("message") if isinstance(commit.get("message"), str) else ""
        message, truncated = _clip(message, self._limits.max_commit_message_chars)
        name = author.get("name") if isinstance(author.get("name"), str) else None
        login = user.get("login") if isinstance(user.get("login"), str) else None
        return {
            "sha": raw.get("sha"),
            "message": message,
            "message_truncated": truncated,
            "author": name or login,
        }

    def _comment_item(self, raw: Mapping[str, Any]) -> dict[str, Any]:
        user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
        body = raw.get("body") if isinstance(raw.get("body"), str) else ""
        body, truncated = _clip(body, self._limits.max_comment_chars)
        return {
            "id": raw.get("id"),
            "html_url": raw.get("html_url"),
            "user": user.get("login"),
            "body": body,
            "body_truncated": truncated,
            "created_at": raw.get("created_at"),
        }

    def _mask(self, text: str) -> str:
        if not text or not self._token:
            return text
        return text.replace(self._token, "***")

    def _mask_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, dict):
            return {key: self._mask_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._mask_value(item) for item in value]
        return value

    def _error(self, exc: GitHubAPIError) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "code": exc.code,
            "error": self._mask(str(exc)),
            "status_code": exc.status_code,
            "result_unknown": exc.result_unknown,
        }
        if exc.details:
            payload.update(self._mask_value(exc.details))
        return payload


def _clean_token(token: str | None) -> str | None:
    if token is None:
        return None
    if not isinstance(token, str):
        raise ValueError("GitHub Token 无效。")
    text = token.strip()
    if any(char.isspace() for char in text):
        raise ValueError("GitHub Token 无效。")
    return text or None


def _validate_limits(limits: GitHubLimits) -> GitHubLimits:
    numbers = (
        limits.per_page,
        limits.max_commits,
        limits.max_files,
        limits.max_comments,
        limits.max_open_pulls,
        limits.max_patch_chars,
        limits.max_commit_message_chars,
        limits.max_comment_chars,
        limits.max_pages,
    )
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in numbers):
        raise ValueError("GitHub 读取上限必须是正整数。")
    if limits.per_page > 100:
        raise ValueError("GitHub 每页数量不能超过 100。")
    return limits


def _status_error(status: int, headers: Mapping[str, str], payload: Any, *, write: bool) -> GitHubAPIError:
    message = _github_message(payload)
    if _is_rate_limited(status, headers, message):
        return GitHubAPIError("github_rate_limited", f"GitHub 限流：{message}", status_code=status)
    if status == 401:
        return GitHubAPIError("github_permission_denied", f"GitHub 认证失败：{message}", status_code=401)
    if status == 403:
        return GitHubAPIError("github_permission_denied", f"GitHub 拒绝访问：{message}", status_code=403)
    if status == 404:
        return GitHubAPIError(
            "not_found",
            "GitHub 返回 404。资源不存在，或当前身份无权查看。",
            status_code=404,
        )
    if status == 422:
        return GitHubAPIError("github_validation_failed", f"GitHub 校验失败：{message}", status_code=422)
    if write and status >= 500 and payload is None:
        return GitHubAPIError(
            "github_result_unknown",
            "写请求没有收到可解析的 GitHub 响应。不能确认是否已执行，不会自动重发。",
            status_code=status,
            result_unknown=True,
        )
    return GitHubAPIError("github_unavailable", f"GitHub 请求失败（{status}）：{message}", status_code=status)


def _summarize_pr(payload: Mapping[str, Any]) -> dict[str, Any]:
    head = payload.get("head") if isinstance(payload.get("head"), dict) else {}
    base = payload.get("base") if isinstance(payload.get("base"), dict) else {}
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
    head_owner = head_repo.get("owner") if isinstance(head_repo.get("owner"), dict) else {}
    repo_name = None
    if isinstance(head_owner.get("login"), str) and isinstance(head_repo.get("name"), str):
        repo_name = f"{head_owner['login']}/{head_repo['name']}"
    return {
        "number": payload.get("number"),
        "title": payload.get("title") if isinstance(payload.get("title"), str) else "",
        "body": payload.get("body") if isinstance(payload.get("body"), str) else "",
        "state": payload.get("state"),
        "html_url": payload.get("html_url") if isinstance(payload.get("html_url"), str) else None,
        "draft": bool(payload.get("draft")),
        "merged": bool(payload.get("merged")),
        "user": user.get("login") if isinstance(user.get("login"), str) else None,
        "head": {
            "ref": head.get("ref"),
            "sha": head.get("sha"),
            "label": head.get("label"),
            "repo": repo_name,
        },
        "base": {"ref": base.get("ref"), "sha": base.get("sha")},
    }


def _created_pr(
    payload: Mapping[str, Any] | None,
    *,
    reused: bool,
    head: str,
    base: str,
    note: str | None = None,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise GitHubAPIError(
            "github_result_unknown" if not reused else "github_unavailable",
            "Pull Request 响应无法解析。",
            result_unknown=not reused,
        )
    summary = _summarize_pr(payload)
    number = summary.get("number")
    html_url = summary.get("html_url")
    if not isinstance(number, int) or isinstance(number, bool) or not isinstance(html_url, str) or not html_url:
        raise GitHubAPIError(
            "github_result_unknown" if not reused else "github_unavailable",
            "Pull Request 响应缺少编号或 URL。不会自动重发。" if not reused else "已有 Pull Request 的响应缺少编号或 URL。",
            result_unknown=not reused,
        )
    result = {
        "ok": True,
        "result_unknown": False,
        "reused": reused,
        "number": number,
        "html_url": html_url,
        "head": head,
        "base": base,
        "title": summary.get("title") or "",
        "state": summary.get("state"),
    }
    if note:
        result["note"] = note
    return result
