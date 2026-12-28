"""FastAPI 应用入口。

ARH 本地后端：单实例锁、数据目录迁移、Bearer 身份校验。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from agent.core.logging_config import configure_logging
from agent.env_utils import load_environment

load_environment()
configure_logging()

from agent.api import dashboard_router, model_router, project_router, router  # noqa: E402
from agent.api.run_routes import run_router  # noqa: E402
from agent.core import settings  # noqa: E402
from agent.core.auth import LocalAccessMiddleware  # noqa: E402
from agent.core.http_errors import error_payload, error_response  # noqa: E402
from agent.core.persistence import run_startup_persistence, store_is_writable  # noqa: E402
from agent.core.graph import get_store  # noqa: E402
from agent.core.run_manager import RunManager  # noqa: E402
from agent.core.session_token import clear_session_token, rotate_session_token  # noqa: E402
from agent.core.single_instance import (  # noqa: E402
    SingleInstanceError,
    acquire_single_instance,
    release_single_instance,
)
from agent.store import StoreConflictError, StoreError, StoreNotFoundError, StoreValidationError  # noqa: E402


@asynccontextmanager
async def lifespan(app: FastAPI):
    lock = None
    manager = None
    if not settings.DISABLE_SINGLE_INSTANCE:
        lock = acquire_single_instance()
    try:
        run_startup_persistence()
        token = rotate_session_token(settings.SESSION_TOKEN_PATH)
        app.state.session_token = token
        app.state.store_ok = store_is_writable()
        manager = RunManager(get_store())
        app.state.run_manager = manager
        yield
    finally:
        try:
            if manager is not None:
                await run_in_threadpool(manager.shutdown)
        finally:
            clear_session_token(settings.SESSION_TOKEN_PATH)
            release_single_instance(lock)


app = FastAPI(
    title="ARH",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(HTTPException)
async def http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict) and "error" in detail:
        return JSONResponse(status_code=exc.status_code, content=detail)
    message = str(detail) if detail else "请求失败"
    code = "invalid_request" if exc.status_code == 400 else "not_found" if exc.status_code == 404 else "conflict_active_run" if exc.status_code == 409 else "not_implemented" if exc.status_code == 501 else "unauthenticated" if exc.status_code == 401 else "origin_denied" if exc.status_code == 403 else "storage_failed"
    return JSONResponse(status_code=exc.status_code, content=error_payload(code, message))


@app.exception_handler(SingleInstanceError)
async def single_instance_handler(_request: Request, exc: SingleInstanceError) -> JSONResponse:
    return JSONResponse(status_code=503, content=error_payload("conflict_active_run", str(exc)))


@app.exception_handler(StoreError)
async def store_error_handler(_request: Request, exc: StoreError) -> JSONResponse:
    status = 500
    if isinstance(exc, StoreNotFoundError):
        status = 404
    elif isinstance(exc, StoreConflictError):
        status = 409
    elif isinstance(exc, StoreValidationError):
        status = 400
    return error_response(status, exc.code, exc.message, exc.details)


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(_request: Request, _exc: sqlite3.Error) -> JSONResponse:
    return error_response(500, "storage_failed", "无法写入或读取业务数据库，请重试。")


app.add_middleware(LocalAccessMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.allowed_origins()),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

app.include_router(router)
app.include_router(dashboard_router)
app.include_router(project_router)
app.include_router(model_router)
app.include_router(run_router)
