from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.backends.local_shell import build_run_backend


def main() -> None:
    """验证 RunShellBackend 对目录读取、目录写入和只读 Skill 返回可恢复错误。"""

    root = Path(tempfile.mkdtemp(prefix="arh-file-tools-"))
    try:
        project = root / "project"
        skills = root / "skills"
        data_dir = root / "data"
        project.mkdir()
        skills.mkdir()
        data_dir.mkdir()
        (project / "test_demo.py").write_text("def test_demo():\n    assert True\n", encoding="utf-8")
        (skills / "SKILL.md").write_text("# skill\n", encoding="utf-8")
        files = build_run_backend(
            project_id="demo",
            project_root=str(project),
            run_id="run-file-tools",
            task_kind="coding",
            data_dir=data_dir,
            skills_dir=skills,
        ).files

        read_dir = files.read("/project")
        if not read_dir.error or "目录" not in read_dir.error:
            raise AssertionError(f"读取目录应返回可恢复错误，实际: {read_dir}")

        write_dir = files.write("/project", "should not overwrite a directory")
        if not write_dir.error:
            raise AssertionError(f"写入目录应返回可恢复错误，实际: {write_dir}")

        read_file = files.read("/project/test_demo.py")
        if read_file.error or not read_file.file_data or "assert True" not in read_file.file_data["content"]:
            raise AssertionError(f"读取具体文件应成功，实际: {read_file}")

        protected_write = files.write("/skills/new-skill.md", "# bad")
        if not protected_write.error or (skills / "new-skill.md").exists():
            raise AssertionError(f"/skills 应保持只读，实际: {protected_write}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("file tools recoverable errors verified")


if __name__ == "__main__":
    main()
