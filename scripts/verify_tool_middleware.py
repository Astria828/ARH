from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.backends.local_shell import build_run_backend
from agent.core.middleware.tool_sanitize import ToolInputRejected, sanitize_workspace_path


def main() -> None:
    """验证工具入参清洗仍拒绝工作区外路径和 .secrets。"""

    root = Path(tempfile.mkdtemp(prefix="arh-tool-middleware-"))
    try:
        project = root / "project"
        skills = root / "skills"
        data_dir = root / "data"
        project.mkdir()
        skills.mkdir()
        data_dir.mkdir()
        readme = project / "README.md"
        readme.write_text("# demo\n", encoding="utf-8")
        backend = build_run_backend(
            project_id="demo",
            project_root=str(project),
            run_id="run-sanitize",
            task_kind="coding",
            data_dir=data_dir,
            skills_dir=skills,
        ).files

        try:
            sanitize_workspace_path("E:\\outside", argument_name="path", backend=backend)
        except ToolInputRejected:
            pass
        else:
            raise AssertionError("工作区外 Windows 绝对路径应该被 middleware 拦截")

        try:
            sanitize_workspace_path(".secrets/token.txt", argument_name="path", backend=backend)
        except ToolInputRejected:
            pass
        else:
            raise AssertionError(".secrets 敏感目录应该被 middleware 拦截")

        normalized = sanitize_workspace_path(str(readme), argument_name="path", backend=backend)
        if normalized != "README.md":
            raise AssertionError(f"项目内绝对路径应转换成相对路径，实际: {normalized}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("tool middleware verification passed")


if __name__ == "__main__":
    main()
