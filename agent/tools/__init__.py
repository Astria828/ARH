"""Agent 自定义工具包导出入口。

DeepAgents 创建智能体时会从这里统一导入项目内置工具，避免工厂函数分散感知每个工具文件。
当前工具主要分为三类：

1. 资料获取工具：联网搜索、读取指定 URL；
2. Review 结构化记录工具：把审查发现写入业务 Store；
3. 运行上下文辅助能力：由各工具内部读取 thread_id、任务类型等 LangGraph 配置。

GitHub 读取工具从这里导出。创建 PR 和发布评论不导出，要等运行管理器记录本轮授权后再挂载。
"""

from __future__ import annotations

# 网页读取工具：用于读取用户给定的官方文档、错误页面或资料链接。
from .fetch_url_tools import fetch_url
# Review 工具：用于结构化保存和读取代码审查发现。
from .reviewer_tools import (
    add_review_finding,
    get_review_diff_summary,
    list_review_findings,
    load_default_review_rules,
    read_review_report,
    validate_review_finding_location,
)
# GitHub 读取工具：公开 PR 可以匿名读取。写工具不在这里导出。
from .github_tools import get_github_pull_request_context
# 联网搜索工具：用于在本地上下文不足时补充外部公开资料。
from .web_search import web_search

# 明确声明对外工具列表，避免调用方依赖模块内的临时变量或辅助函数。
__all__ = [
    "add_review_finding",
    "fetch_url",
    "get_github_pull_request_context",
    "get_review_diff_summary",
    "list_review_findings",
    "load_default_review_rules",
    "read_review_report",
    "validate_review_finding_location",
    "web_search",
]
