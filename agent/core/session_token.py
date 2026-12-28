from __future__ import annotations

import logging
import os
import secrets
import stat
import subprocess
from pathlib import Path

logger = logging.getLogger("agent.session_token")


def _restrict_to_current_user(path: Path) -> None:
    """尽量把令牌文件权限限制为当前 Windows 用户。"""

    if os.name != "nt":
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        return
    user = (os.environ.get("USERNAME") or "").strip()
    if not user:
        return
    subprocess.run(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
        check=False,
        capture_output=True,
        text=True,
    )


def rotate_session_token(path: Path) -> str:
    """生成新的本地服务令牌并写入 runtime 文件。每次启动轮换。"""

    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    path.write_text(token, encoding="utf-8")
    _restrict_to_current_user(path)
    logger.info("已轮换本地服务令牌")
    return token


def read_session_token(path: Path) -> str | None:
    if not path.exists():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def clear_session_token(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("清理本地服务令牌文件失败", exc_info=True)
