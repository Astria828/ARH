"""Deterministic task classification for project permissions."""

from __future__ import annotations

import re
from typing import Literal

TaskKind = Literal["coding", "analysis", "planning", "qa", "sync", "inspect", "review"]
FILE_PROPOSAL_TASKS = frozenset({"analysis", "inspect", "qa"})

_PREFIX = r"(?:(?:请(?:你)?|帮我|给我|我想(?:让你)?|我需要|现在|直接|先|继续|确认|同意|please\b)\s*)*"
_SENTENCE = re.compile(r"[，,。；;！？!?\n]")
_CLAUSE = re.compile(
    r"然后|接着|随后|并且?|之后|以后|"
    r"后(?=\s*(?:再|把|将|创建|改写|修改))|再(?=\s*(?:帮我|把|将|创建|改写|修改|写|新建))|\b(?:then|and)\b",
    re.IGNORECASE,
)
_READ_LIMIT = re.compile(
    r"^(?:(?:请(?:你)?|帮我|先|本轮|这次|继续)\s*)*"
    r"(?:(?:不要|别|请勿|不可|禁止|无需)(?:再)?(?:修改|改|动代码|写入|创建文件|新建文件|实施)|"
    r"不(?:改|修改)(?:代码|文件|任何内容|项目)|"
    r"(?:只|仅)(?:做)?\s*(?:读(?:$|核查|分析|查看|检查|读取|方式|模式)|读取|读一下|分析|查看|审查|回答|给(?:出)?(?:建议|方案)|做方案|review)|"
    r"read[- ]only\b|do not modify\b|without modifying\b|review only\b|explain only\b)",
    re.IGNORECASE,
)
_QUESTION = re.compile(
    rf"^{_PREFIX}(?:解释|说明|告诉我|想知道|想了解|如何|怎么|怎样|为什么|请问|是否|能否|能不能|可不可以|"
    r"\b(?:how|what|why|whether|explain)\b)", re.IGNORECASE,
)
_PLAN_FIRST = re.compile(
    r"(?:^|[，,。；;！!\n])\s*(?:请\s*)?(?:(?:先|只|仅)(?:帮我|给我)?"
    r"(?:给出?|列出?|做|写|提供|生成|制[订定]?|设计)[^。！？\n]{0,18}(?:方案|计划)|"
    r"先(?:做)?方案|plan only|plan first)",
    re.IGNORECASE,
)
_FILE_ACTION = re.compile(
    rf"^{_PREFIX}(?P<object>(?:(?:把|将|根据|基于|按|用).+?)?)"
    r"(?P<verb>创建|新建|修改|改写|重写|改一下|写入|写到|写进|写(?=个|一)|保存为|保存到|另存为|"
    r"create\b|write\b|rewrite\b|edit\b|save\b)\s*(?P<target>.*)$",
    re.IGNORECASE,
)
_FILE_TARGET = re.compile(
    r"文件|文档|脚本|目录|\b(?:file|document|script|directory|dockerfile|makefile)\b|"
    r"[/\\][\w.-]+|[\w-]+\.[a-z0-9][a-z0-9_-]*", re.IGNORECASE,
)
_INDIRECT = re.compile(r"如何|怎么|怎样|是否|能否|能不能|可不可以|\b(?:how|whether)\b", re.IGNORECASE)
_ADVICE = re.compile(r"是什么|怎么做|如何做|会发生什么|可以吗|行不行|的(?:方案|计划|步骤|方法|命令|流程|示例)(?:\s|$)")
_CODING = re.compile(
    rf"^{_PREFIX}(?:(?:把|将|根据|基于|按|参照)(?P<object>.+?))?"
    r"(?:开始(?:实施|修改)|确定实施|确认该方案|执行方案|实施|编写(?:代码|测试)|生成代码|修改(?!建议|方案|计划)|"
    r"修复(?!方案|建议|计划)|新增|增加|实现|开发|改为|改成|改造|迁移|切换为|替换为|接入|升级|重构|删除功能|运行测试)"
    r"\s*(?P<target>.*)$",
    re.IGNORECASE,
)
_SYNC = re.compile(
    rf"^{_PREFIX}(?:(?:git\s+)?(?:pull|fetch|push|commit)\b|拉取|同步远程|更新远程|拉一下|获取远程|推送|提交|"
    r"(?:创建|新建|发起|发布)\s*(?:pr\b|pull request\b)|(?:发布|发表|添加)\s*(?:pr\s*)?(?:一条)?评论)",
    re.IGNORECASE,
)
_REVIEW = re.compile(r"review|代码审查|代码评审|审查本轮|审查本地|审查当前|(?:审查|评审|检查)\s*(?:这个\s*)?pr|pr\s*(?:审查|评审)|审查报告|pr diff", re.IGNORECASE)
_INSPECT = re.compile(r"有哪些项目|工作目录|本地工作|workspace|项目列表")
_ANALYSIS = re.compile(r"分析|解析|目录结构|梳理|查看|检查一下|帮我看看|读取")
_PLAN = re.compile(r"方案|计划|设计|实施步骤|先列出|修改建议|实施建议")


def _clauses(prompt: str) -> list[str]:
    clauses = []
    for sentence in _SENTENCE.split(prompt):
        sentence = sentence.strip()
        if _QUESTION.match(sentence) and _INDIRECT.search(sentence):
            clauses.append(sentence)
        else:
            clauses.extend(part.strip() for part in _CLAUSE.split(sentence) if part.strip())
    return clauses


def explicitly_read_only(prompt: str) -> bool:
    return any(_READ_LIMIT.search(clause) for clause in _clauses(prompt))


def explicitly_requests_explanation(prompt: str) -> bool:
    return any(_QUESTION.search(clause) for clause in _clauses(prompt))


def explicitly_requests_plan(prompt: str) -> bool:
    if _PLAN_FIRST.search(prompt):
        return True
    text = prompt.lower()
    has_review_source = any(marker in text for marker in ("审查报告", "findings", "/reviews/"))
    return has_review_source and any(
        marker in text for marker in ("修复方案", "修改方案", "整改方案", "生成方案", "给我一个方案")
    )


def _is_direct_action(match: re.Match) -> bool:
    return not _INDIRECT.search(match["object"] or "") and not _ADVICE.search(match["target"])


def explicitly_requests_file_write(prompt: str) -> bool:
    if explicitly_read_only(prompt) or explicitly_requests_plan(prompt):
        return False
    seen_file_read = False
    for clause in _clauses(prompt):
        action = _FILE_ACTION.match(clause)
        if action and _is_direct_action(action):
            target = action["target"]
            if not re.match(r"(?:(?:github)\s+)?(?:pr\b|pull request\b)", target, re.IGNORECASE):
                if _FILE_TARGET.search(action["object"]) or _FILE_TARGET.search(target):
                    return True
                if seen_file_read and target.lower() in {"它", "它吧", "it"}:
                    return True
        seen_file_read |= bool(re.search(r"读取|读完|读一下|查看|\bread\b", clause, re.IGNORECASE) and _FILE_TARGET.search(clause))
    return False


def classify_task_kind(prompt: str) -> TaskKind:
    """Choose a task kind locally, granting write mode for direct requests."""
    if explicitly_requests_plan(prompt):
        return "planning"
    clauses = _clauses(prompt)
    text = prompt.lower()
    if not explicitly_read_only(prompt):
        if explicitly_requests_file_write(prompt) or any(
            _is_direct_action(match) for clause in clauses if (match := _CODING.match(clause))
        ):
            return "coding"
        if any(_SYNC.search(clause) and not _ADVICE.search(clause) for clause in clauses):
            return "sync"
    if _REVIEW.search(text):
        return "review"
    if explicitly_requests_explanation(prompt):
        return "qa"
    if _INSPECT.search(text):
        return "inspect"
    if _PLAN.search(text):
        return "planning"
    if _ANALYSIS.search(text) or explicitly_read_only(prompt):
        return "analysis"
    return "qa"


def is_read_only_task(task_kind: TaskKind) -> bool:
    return task_kind in {"analysis", "planning", "qa", "inspect", "review"}
