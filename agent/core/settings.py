from __future__ import annotations

import os
from datetime import date
from pathlib import Path

from agent.env_utils import get_env

# ARH 程序目录（本仓库根）。用户数据不再默认写到这里。
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_arh_data_dir() -> Path:
    """返回默认用户数据目录。

    Windows 使用 %LOCALAPPDATA%\\ARH；可用 ARH_DATA_DIR 覆盖。
    不再默认写入程序仓库内的 data/。
    """

    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if local_appdata:
            return Path(local_appdata) / "ARH"
    return Path.home() / ".arh"


def _env_flag(name: str, default: bool = False) -> bool:
    value = get_env(name, "1" if default else "0").strip().lower()
    return value in {"1", "true", "yes", "on"}


APP_NAME = "ARH"
HOST = get_env("ARH_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(get_env("ARH_PORT", "2024"))
UI_PORT = int(get_env("ARH_UI_PORT", "3000"))
DISABLE_SINGLE_INSTANCE = _env_flag("ARH_DISABLE_SINGLE_INSTANCE")

ARH_DATA_DIR = Path(get_env("ARH_DATA_DIR", str(_default_arh_data_dir()))).expanduser().resolve()
DATA_DIR = Path(get_env("ARH_STORE_DIR", str(ARH_DATA_DIR / "data"))).expanduser().resolve()
CHECKPOINT_DB_PATH = Path(
    get_env("CHECKPOINT_DB_PATH", str(DATA_DIR / "checkpoints.sqlite"))
).resolve()
STORE_DB_PATH = Path(get_env("STORE_DB_PATH", str(DATA_DIR / "store.sqlite"))).resolve()
LANGGRAPH_STORE_DB_PATH = Path(
    get_env("LANGGRAPH_STORE_DB_PATH", str(DATA_DIR / "langgraph_store.sqlite"))
).resolve()

LOG_DIR = Path(get_env("ARH_LOG_DIR", str(ARH_DATA_DIR / "logs"))).expanduser().resolve()
LOG_LEVEL = get_env("ARH_LOG_LEVEL", "INFO").upper()
LOG_ROTATION_WHEN = get_env("ARH_LOG_WHEN", "midnight")
LOG_ROTATION_INTERVAL = int(get_env("ARH_LOG_INTERVAL", "1"))
LOG_RETENTION_DAYS = int(get_env("ARH_LOG_RETENTION_DAYS", "14"))

RUNTIME_DIR = ARH_DATA_DIR / "runtime"
CACHE_DIR = ARH_DATA_DIR / "cache"
TEMP_DIR = ARH_DATA_DIR / "temp"
SESSION_TOKEN_PATH = RUNTIME_DIR / "session-token"

# 内置 Skill 仍从程序目录只读加载。用户项目根不再默认落到 E:\\ai_workspace。
SKILLS_DIR = PROJECT_ROOT / "agent" / "skills"
WORKSPACE_ROOT = Path(
    get_env("ARH_INTERNAL_WORKSPACE", str(RUNTIME_DIR / "workspace"))
).expanduser().resolve()
PROJECTS_DIR = WORKSPACE_ROOT / "projects"


def allowed_hosts() -> tuple[str, ...]:
    """业务请求允许的 Host。第一阶段只使用 127.0.0.1。"""

    return (
        "127.0.0.1",
        f"127.0.0.1:{PORT}",
    )


def allowed_origins() -> tuple[str, ...]:
    """有 Origin 时必须精确匹配的来源。"""

    return (
        f"http://127.0.0.1:{PORT}",
        f"http://127.0.0.1:{UI_PORT}",
    )


def log_date_text(target_date: date | None = None) -> str:
    """返回历史日志文件使用的日期文本。"""

    return (target_date or date.today()).isoformat()


def backend_log_path(target_date: date | None = None) -> Path:
    """返回后端日志路径。"""

    if target_date is None:
        return LOG_DIR / "backend.log"
    return LOG_DIR / f"backend.log.{log_date_text(target_date)}"


def agent_log_path(target_date: date | None = None) -> Path:
    """返回 Agent 运行日志路径。"""

    if target_date is None:
        return LOG_DIR / "agent-runs.log"
    return LOG_DIR / f"agent-runs.log.{log_date_text(target_date)}"


BACKEND_LOG_PATH = backend_log_path()
AGENT_LOG_PATH = agent_log_path()
