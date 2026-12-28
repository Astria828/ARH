from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

PROJECT_ROOT = Path(__file__).resolve().parents[1]
LOCAL_ENV = PROJECT_ROOT / ".env"


def _load_non_empty_env(path: Path, *, override: bool) -> None:
    """加载 .env 中的非空变量。

    空值不写入环境变量。已经存在于进程环境中的非空值默认不被 .env 覆盖，
    以便启动器、验证脚本和用户 shell 传入的 ARH_* 优先生效。
    """

    if not path.exists():
        return
    for key, value in dotenv_values(path).items():
        if value is None or value.strip() == "":
            continue
        if override or key not in os.environ or os.environ.get(key, "").strip() == "":
            os.environ[key] = value


def load_environment() -> None:
    """加载 ARH 启动所需的环境变量。"""

    _load_non_empty_env(LOCAL_ENV, override=False)
    os.environ.setdefault("LANGCHAIN_TRACING_V2", "false")
    os.environ.setdefault("LANGSMITH_TRACING", "false")
    os.environ.setdefault("LANGCHAIN_API_KEY", "")


def get_env(name: str, default: str = "") -> str:
    """读取环境变量。每次读取前都会加载 .env，保证脚本与服务入口行为一致。"""

    load_environment()
    return os.environ.get(name, default)


def require_env(name: str) -> str:
    """读取必填环境变量。缺失时尽早失败。"""

    value = get_env(name).strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value
