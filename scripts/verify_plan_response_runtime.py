"""验证方案判断不再依赖仓库地址。

旧的 run_agent_task(repo_url=...) 已移除。这里只检查仍保留给后续运行管理使用的
方案提取、修订判断和用户内容组装。
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from agent.core import runtime


def main() -> None:
    messages = [
        {
            "type": "ai",
            "content": "## 技术方案\n\n1. 读取现有数据存储。\n2. 设计 SQLite DAO。",
        },
        {"type": "ai", "content": "是否确认实施该方案？"},
    ]
    content = runtime._extract_best_plan_text(messages)
    if "SQLite DAO" not in content:
        raise AssertionError(f"应保留完整方案正文，实际：{content}")

    original = "我想把这个项目的数据存储改为：sqlite数据库"
    revision_prompt = "一个用户只能授予一个角色，再生成新的方案"
    if not runtime._is_plan_revision_prompt(revision_prompt):
        raise AssertionError("明确的方案修订要求应被识别")
    qa_prompt = "当前项目的记忆文件内容是什么？"
    if runtime._is_plan_revision_prompt(qa_prompt):
        raise AssertionError("普通问答不能被识别成方案修订")
    revision = runtime._build_plan_user_content(
        prompt=original,
        previous_plan=content,
        revision_prompt=revision_prompt,
    )
    if "上一版技术方案" not in revision or "用户新的修改要求" not in revision:
        raise AssertionError("方案修订内容应包含上一版方案和本次修改要求")
    if "gitee.com" in revision.lower() or "仓库地址" in revision:
        raise AssertionError("方案内容不应再附带仓库地址")

    qa = runtime._build_agent_user_content(task_kind="qa", prompt=qa_prompt)
    if "上一版技术方案" in qa or "是否确认实施该方案" in qa:
        raise AssertionError("普通问答不应包装成方案修订")
    if "gitee" in qa.lower() or "仓库地址" in qa:
        raise AssertionError("问答内容不应再附带仓库地址")

    coding = runtime._build_agent_user_content(
        task_kind="coding",
        prompt=original,
        approved_plan=content,
    )
    if "创建或复用" in coding or "open_gitee" in coding or "自动 commit" not in coding:
        raise AssertionError("编码内容不应要求自动创建 Pull Request")

    print("plan response runtime verification passed")


if __name__ == "__main__":
    main()
