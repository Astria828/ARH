"""Structured proposal for a later, user-confirmed project file operation."""

import re
from typing import Literal

from langchain_core.tools import tool

def is_project_file_path(path: str) -> bool:
    return (
        path.startswith("/project/")
        and not re.search(r'[<>:"`\\|?*\x00-\x1f]', path)
        and all(part not in {"", ".", ".."} for part in path.removeprefix("/project/").split("/"))
    )


@tool(response_format="content_and_artifact")
def propose_file_write(action: Literal["新建", "改写", "写入"], file_path: str, requirements: str):
    """记录待用户确认的单个项目文件操作，当前运行不写文件。

    Args:
        action: 新建、改写或写入。
        file_path: `/project/` 下的文件路径。
        requirements: 要写入的内容或具体改动要求，包含用户要求的格式。
    """
    path = file_path.strip()
    requirements = requirements.strip()
    if not is_project_file_path(path) or len(path) > 1024 or not requirements or len(requirements) > 8000:
        return "请提供项目内文件路径及 8000 字符以内的明确要求。", {"ok": False}
    return (
        f"已记录待确认操作：{action} `{path}`。请提示用户发送‘确认{action}’。",
        {"ok": True, "action": action, "file_path": path, "requirements": requirements},
    )
