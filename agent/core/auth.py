from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from agent.core import settings
from agent.core.http_errors import error_response

logger = logging.getLogger("agent.auth")

PUBLIC_PATHS = {"/health"}


def _normalize_host(value: str) -> str:
    text = value.strip().lower()
    if text.startswith("[") and "]" in text:
        return text
    return text.split("%")[0]


def _host_allowed(host: str) -> bool:
    normalized = _normalize_host(host)
    allowed = {_normalize_host(item) for item in settings.allowed_hosts()}
    return normalized in allowed


def _origin_allowed(origin: str) -> bool:
    if origin.strip().lower() == "null":
        return False
    return origin.strip() in settings.allowed_origins()


class LocalAccessMiddleware(BaseHTTPMiddleware):
    """校验 Host / Origin，并对业务接口强制 Bearer。"""

    async def dispatch(self, request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        path = request.url.path
        if path in PUBLIC_PATHS or request.method == "OPTIONS":
            return await call_next(request)

        host = request.headers.get("host", "")
        if not host or not _host_allowed(host):
            return error_response(403, "origin_denied", "不允许的 Host。ARH 只接受本机回环地址。")

        origin = request.headers.get("origin")
        if origin is not None and not _origin_allowed(origin):
            return error_response(403, "origin_denied", "不允许的来源。请通过 ARH 启动器打开本机界面。")

        expected = getattr(request.app.state, "session_token", None)
        authorization = request.headers.get("authorization", "")
        scheme, _, credential = authorization.partition(" ")
        token = credential.strip() if scheme.lower() == "bearer" else ""
        if not expected or token != expected:
            return error_response(
                401,
                "unauthenticated",
                "本地身份无效或已过期，请通过启动器重新打开 ARH。",
            )
        return await call_next(request)
