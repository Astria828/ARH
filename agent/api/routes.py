from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from agent.core.persistence import store_is_writable

router = APIRouter()


@router.get("/health")
def health(request: Request) -> dict[str, Any]:
    """健康检查。不要求令牌，不返回用户目录或密钥。"""

    store_ok = bool(getattr(request.app.state, "store_ok", False))
    if not store_ok:
        store_ok = store_is_writable()
        request.app.state.store_ok = store_ok
    return {
        "ok": store_ok,
        "name": "ARH",
        "store_ok": store_ok,
    }
