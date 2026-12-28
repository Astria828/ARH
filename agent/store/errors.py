from __future__ import annotations

from typing import Any


class StoreError(Exception):
    """业务库访问错误。code 与 API 文档对齐，供后续路由映射 HTTP 状态。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class StoreNotFoundError(StoreError):
    def __init__(self, message: str, *, code: str = "not_found", details: dict[str, Any] | None = None):
        super().__init__(code, message, details)


class StoreConflictError(StoreError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(code, message, details)


class StoreValidationError(StoreError):
    def __init__(self, message: str, *, code: str = "invalid_request", details: dict[str, Any] | None = None):
        super().__init__(code, message, details)
