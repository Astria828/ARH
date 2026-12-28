from __future__ import annotations

"""Reviewer 子 Agent 使用的 diff 解析与位置校验工具。

这个模块不负责调用模型，也不访问远程代码平台。它的职责很单一：

1. 在已登记项目目录里调用本地 `git diff`，拿到工作区或指定 ref 的 unified diff 文本。
2. 用确定性的 Python 代码解析 diff，提取“本次变更涉及哪些文件”和“新文件中哪些行发生了变更”。
3. 在 reviewer 子 Agent 记录 finding 前，校验 finding 的文件和行号是否真实属于本次 diff。

为什么要单独做这个模块：

- 代码审查不能完全相信模型自己从 diff 里猜行号，LLM 容易出现文件名或行号漂移。
- finding 如果指向不存在的文件或不在本次 diff 中的行，会降低审查报告可信度。
- 把 diff 解析写成确定性工具，可以让 reviewer 子 Agent 专注于判断风险，而不是处理行号细节。
"""

import re
import subprocess
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

from agent.backends.permissions import mask_secrets
from agent.backends.permissions import scrub_subprocess_env
from agent.core.process_registry import managed_process


# 允许作为 git ref 的字符白名单。
#
# 这个正则用于保护 `git diff {base}` 和 `git diff {base}...{head}` 命令。
# base/head 理论上应该是分支名、tag、commit hash 或 HEAD 这类 git ref。
# 如果不做校验，模型可能把 `; rm -rf ...`、`&& command` 等 shell 片段拼进命令。
# 这里限制：
# - 第一个字符必须是字母或数字；
# - 后续只允许字母、数字、点、下划线、斜杠、短横线；
# - 长度最多 181 个字符，避免异常超长输入。
_SAFE_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,180}$")


@dataclass(frozen=True)
class DiffFile:
    """单个变更文件的 diff 摘要。

    `changed_lines` 只记录新文件中的新增或修改行号，用于校验 Reviewer finding
    是否真的落在本次 diff 上。删除行没有新文件行号，第一版不作为行级 finding 目标。
    """

    # diff 中的文件路径，统一使用正斜杠，并且已经去掉 a/ 或 b/ 前缀。
    path: str
    # 新文件中的新增或修改行号。使用 tuple 是为了让 dataclass 在 frozen=True 下更稳定。
    changed_lines: tuple[int, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DiffSummary:
    """本次 review diff 的结构化摘要。"""

    # diff 的基准 ref，例如 master、HEAD、某个 commit hash。
    base: str
    # diff 的目标 ref。为 None 时表示审查工作区相对于 base 的 diff。
    head: str | None
    # 每个变更文件的结构化摘要。
    files: tuple[DiffFile, ...]
    # 原始 unified diff 文本。保留它是为了必要时让 reviewer 子 Agent 查看完整上下文。
    raw_diff: str

    @property
    def changed_file_paths(self) -> tuple[str, ...]:
        """返回本次 diff 涉及的所有文件路径。"""

        # 从 DiffFile 列表中提取 path，前端或工具层可以快速判断某个文件是否属于本次变更。
        return tuple(file.path for file in self.files)

    def changed_lines_for(self, file_path: str) -> set[int]:
        """返回某个文件在新文件侧发生变更的行号集合。"""

        # 先把外部传入路径规整成 diff 内部使用的格式，避免 a/main.py、b/main.py、main.py 比较失败。
        normalized = _finding_path(self, file_path)
        # 在结构化文件列表中查找目标文件。
        for file in self.files:
            # 只要路径完全一致，就把 tuple 行号转换成 set，方便后续 O(1) 判断行号是否存在。
            if file.path == normalized:
                return set(file.changed_lines)
        # 文件不存在时返回空集合，调用方会据此判断 line 不合法。
        return set()


@dataclass
class ReviewEvidence:
    """The retrieved basis shared by the Reviewer and its parent for one run."""

    summary: DiffSummary | None = None
    source: str = ""
    sealed: bool = False
    lock: RLock = field(default_factory=RLock)

    def remember(self, summary: DiffSummary, source: str) -> None:
        with self.lock:
            if self.sealed and (self.summary != summary or self.source != source):
                raise ValueError("本轮已记录审查发现。请另开一轮审查其他基线。")
            self.summary = summary
            self.source = source


review_evidence: ContextVar[ReviewEvidence | None] = ContextVar("review_evidence", default=None)


def _validate_git_ref(value: str, *, name: str) -> str:
    """校验 git ref，避免模型把 shell 片段塞进 diff 命令。"""

    # 去掉用户或模型输入两端空白，避免 ` master ` 这种正常输入被误判。
    ref = value.strip()
    # 空字符串和不符合白名单的 ref 都拒绝。
    # 这里主动抛 ValueError，让上层工具返回清晰错误，而不是执行危险命令。
    if not ref or not _SAFE_GIT_REF_RE.fullmatch(ref):
        raise ValueError(f"{name} 必须是有效的 Git 分支名、标签或提交 ID。")
    # 返回规整后的安全 ref，后续可以拼接到 git diff 命令。
    return ref


def run_project_git_diff(root: str, *, base: str = "HEAD", head: str | None = None) -> str:
    """在项目根目录执行只读 git diff。不使用 shell，也不带入凭据环境。"""

    base_ref = _validate_git_ref(base, name="base")
    head_ref = _validate_git_ref(head, name="head") if head else None
    range_expr = f"{base_ref}...{head_ref}" if head_ref else base_ref
    def git(*args: str) -> str:
        with managed_process(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.quotePath=false", *args],
            cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=scrub_subprocess_env(),
        ) as (process, stop):
            try:
                output, _ = process.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                stop()
                raise RuntimeError("读取本地 Git 差异超时。") from None
            if process.returncode != 0:
                raise RuntimeError("无法读取指定的 Git 差异，请检查项目和比较基准。")
            return output

    if Path(git("rev-parse", "--show-toplevel").strip()).resolve() != Path(root).resolve():
        raise RuntimeError("当前项目目录不是 Git 仓库根。请改用此会话保存的本轮变更。")
    return mask_secrets(git(
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        range_expr,
        "--",
    ))


def _normalize_diff_path(path: str) -> str:
    """统一 diff 文件路径，去掉 a/、b/ 前缀并转换为正斜杠。"""

    # Git diff 在 Windows 上也通常使用正斜杠；这里额外把反斜杠转换掉，兼容工具入参。
    normalized = path.strip().replace("\\", "/")
    # unified diff 的文件路径经常形如 a/main.py 或 b/main.py。
    # reviewer finding 通常只写 main.py，所以内部统一去掉前缀。
    if normalized.startswith("a/") or normalized.startswith("b/"):
        normalized = normalized[2:]
    # 返回标准化路径，供文件集合和 finding 校验共用。
    return normalized


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

 
def _finding_path(summary: DiffSummary, file: str) -> str:
    name = file.strip().replace("\\", "/").removeprefix("/project/")
    return name if name in summary.changed_file_paths else _normalize_diff_path(name)

 
def parse_unified_diff(diff_text: str, *, base: str = "HEAD", head: str | None = None) -> DiffSummary:
    """Parse changed paths and actual added lines from a unified diff."""
    files: dict[str, set[int]] = {}
    current: str | None = None
    previous: str | None = None
    new_line = old_remaining = new_remaining = 0
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            _, marker, target = line[11:].rpartition(" b/")
            current = target if marker else None
            previous = None
            old_remaining = new_remaining = 0
            if current is not None:
                files.setdefault(current, set())
        elif match := _HUNK.match(line):
            old_remaining = int(match[2]) if match[2] is not None else 1
            new_line = int(match[3])
            new_remaining = int(match[4]) if match[4] is not None else 1
        elif old_remaining or new_remaining:
            if line.startswith("+") and new_remaining:
                if current in files:
                    files[current].add(new_line)
                new_line += 1
                new_remaining -= 1
            elif line.startswith("-") and old_remaining:
                old_remaining -= 1
            elif line.startswith(" ") and old_remaining and new_remaining:
                new_line += 1
                old_remaining -= 1
                new_remaining -= 1
        elif line.startswith("--- "):
            previous = line[4:].split("\t", 1)[0].removeprefix("a/")
        elif line.startswith("+++ "):
            new = line[4:].split("\t", 1)[0].removeprefix("b/")
            current = previous if new == "/dev/null" else new
            if current and current != "/dev/null":
                files.setdefault(current, set())

    return DiffSummary(
        base, head, tuple(DiffFile(path, tuple(sorted(lines))) for path, lines in sorted(files.items())), diff_text,
    )

 
def validate_finding_location(summary: DiffSummary, *, file: str, line: int | None) -> tuple[bool, str]:
    """校验 finding 是否指向本次 diff 中真实存在的文件和变更行。"""

    # 统一用户、模型或工具传入的文件路径格式，避免 a/、b/、反斜杠导致误判。
    normalized = _finding_path(summary, file)
    # 把本次 diff 中的文件路径转成 set，方便判断 finding 文件是否属于本次变更。
    changed_files = set(summary.changed_file_paths)
    # 如果文件不在本次 diff 中，finding 就不可信，直接拒绝。
    if normalized not in changed_files:
        return False, f"文件不在本次 diff 中: {file}"
    # 没有行号时，只做文件级校验。文件属于本次 diff，就允许记录文件级 finding。
    if line is None:
        return True, "文件属于本次 diff，未指定行号。"
    # 读取该文件所有新增/修改行号。
    changed_lines = summary.changed_lines_for(normalized)
    # 指定了行号时，必须落在新增/修改行集合内。
    # 这样可以避免 reviewer 把 finding 指向旧代码、上下文行或不存在的行。
    if line not in changed_lines:
        return False, f"行号 {line} 不是文件 {normalized} 的新增或修改行。"
    # 文件和行号都通过校验，finding 可以保存。
    return True, "finding 位置有效。"
