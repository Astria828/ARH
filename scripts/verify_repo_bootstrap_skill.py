from __future__ import annotations

import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core.settings import SKILLS_DIR
from agent.prompt import get_system_prompt


def main() -> None:
    """验证本地项目分析和编码实施 skill 已接入提示词，且不再要求克隆或自动发布。"""

    skill_path = SKILLS_DIR / "project-bootstrap-analysis" / "SKILL.md"
    if not skill_path.exists():
        raise AssertionError(f"缺少 skill 文件：{skill_path}")

    content = skill_path.read_text(encoding="utf-8")
    required_terms = [
        "/project",
        "execute",
        "README.md",
        "测试方式",
        "是否确认实施该方案？",
    ]
    missing = [term for term in required_terms if term not in content]
    if missing:
        raise AssertionError(f"project-bootstrap-analysis skill 缺少关键内容：{missing}")
    if "gitee.com" in content.lower() or "git clone" in content.lower():
        raise AssertionError("项目分析 skill 仍要求克隆远程仓库")

    prompt = get_system_prompt("planning")
    if "project-bootstrap-analysis" not in prompt or "fetch_url" not in prompt:
        raise AssertionError("系统提示词没有包含项目分析技能或 fetch_url 使用规则")

    coding_skill_path = SKILLS_DIR / "ai-coding-implementation" / "SKILL.md"
    if not coding_skill_path.exists():
        raise AssertionError(f"缺少 skill 文件：{coding_skill_path}")

    coding_content = coding_skill_path.read_text(encoding="utf-8")
    coding_required_terms = [
        "本地项目代码实施",
        "不要反复读同一个文件",
        "/project",
        "真实验证",
    ]
    coding_missing = [term for term in coding_required_terms if term not in coding_content]
    if coding_missing:
        raise AssertionError(f"ai-coding-implementation skill 缺少关键内容：{coding_missing}")
    if "open_gitee_pull_request" in coding_content or "git push" in coding_content:
        raise AssertionError("编码 skill 仍要求推送或调用旧平台发布工具")

    coding_prompt = get_system_prompt("coding")
    if "ai-coding-implementation" not in coding_prompt:
        raise AssertionError("系统提示词没有要求 coding 使用 ai-coding-implementation")
    if "gitee" in coding_prompt.lower() or "open_gitee" in coding_prompt:
        raise AssertionError("编码提示词仍包含旧平台默认流程")
    if "不要 `git add`" not in coding_prompt:
        raise AssertionError("编码提示词没有禁止自动提交")

    print("project bootstrap skill verification passed")


if __name__ == "__main__":
    main()
