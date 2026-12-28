from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.memory import load_workspace_memory
from agent.core.middleware.context_injection import build_project_context_notice
from agent.prompt import get_system_prompt


def main() -> None:
    """验证工作区记忆和系统提示使用当前项目虚拟路径。"""

    memory = load_workspace_memory()
    for term in ("/project", "/skills", "/memories/project.md", "/reviews", "/artifacts", "/temp"):
        if term not in memory:
            raise AssertionError(f"工作区记忆缺少目录说明: {term}")
    for stale in ("/projects", "runtimes/", "policies/"):
        if stale in memory:
            raise AssertionError(f"工作区记忆仍包含旧目录说明: {stale}")

    prompt = get_system_prompt("coding")
    for term in ("长期记忆", "/project", "/memories/project.md"):
        if term not in prompt:
            raise AssertionError(f"系统提示词未注入当前项目说明: {term}")
    notice = build_project_context_notice(
        project_name="本地项目", permission_mode="read", memory_content=memory,
        model_capabilities={"text": True, "streaming": True, "tools": True, "images": False},
    )
    assert all(term in notice for term in ("本地项目", "只读", "项目规则", "流式工具调用"))
    assert "图像" not in notice

    print("workspace memory verification passed")


if __name__ == "__main__":
    main()
