from __future__ import annotations

import hashlib
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.settings import SKILLS_DIR


PROJECT_SKILLS_DIR = PROJECT_ROOT / "agent" / "skills"
SYNCED_SKILLS = (
    "project-bootstrap-analysis",
    "ai-coding-implementation",
    "code-review",
)


def _sha256(path: Path) -> str:
    """计算 skill 文件指纹，用来判断源码目录和运行时目录是否完全一致。"""

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_skill(path: Path) -> str:
    """读取 skill 内容，并兼容少数编辑器写入的 UTF-8 BOM。"""

    return path.read_text(encoding="utf-8-sig")


def main() -> None:
    """验证 DeepAgents 运行目录里的技能与程序内置资源一致。"""

    for skill_name in SYNCED_SKILLS:
        source = PROJECT_SKILLS_DIR / skill_name / "SKILL.md"
        runtime = SKILLS_DIR / skill_name / "SKILL.md"

        if not source.exists():
            raise AssertionError(f"项目源码缺少 skill：{source}")
        if not runtime.exists():
            raise AssertionError(f"运行时目录缺少 skill：{runtime}")
        if _sha256(source) != _sha256(runtime):
            raise AssertionError(f"skill 未同步：{source} -> {runtime}")

        text = _read_skill(runtime)
        if "git -C projects" in text or "projects/projects" in text:
            raise AssertionError(f"skill 仍使用旧的 projects 路径：{runtime}")
        if "/project" not in text:
            raise AssertionError(f"skill 没有把项目根写成 /project：{runtime}")
        if "gitee.com" in text.lower() or "open_gitee" in text:
            raise AssertionError(f"skill 仍包含旧平台默认流程：{runtime}")
        if "所有面向用户的自然语言输出必须使用中文" not in text and "解释和报告使用中文" not in text:
            raise AssertionError(f"skill 缺少中文输出规则：{runtime}")

    print("skills 同步验证通过")


if __name__ == "__main__":
    main()
