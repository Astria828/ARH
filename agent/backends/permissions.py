"""后端安全校验模块。

这个文件提供路径和命令的通用安全函数，主要覆盖三类风险：

1. 路径风险：
   - 防止 Agent 通过绝对路径或 `..` 访问工作区外文件。
2. 命令风险：
   - 限制模型只能执行少量项目需要的命令族。
   - 拦截管道、重定向、删除、关机、注册表等危险操作。
3. Git 参数风险：
   - 分支名、提交信息来自模型输出，必须在进入 shell 前做归一化和校验。
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath


class WorkspacePermissionError(PermissionError):
    """工作区或命令权限错误。

    继承 `PermissionError` 的好处是：
    - 调用方可以按标准权限异常处理；
    - middleware 能识别这是可恢复的安全拒绝，而不是系统崩溃；
    - 错误语义比普通 `ValueError` 更明确。
    """


def assert_path_inside(path: Path, root: Path) -> Path:
    """确认 path 解析后仍位于 root 工作区内。

    参数：
        path: 待校验路径，可以是相对路径或绝对路径。
        root: 工作区根目录。

    返回：
        解析后的绝对路径。

    抛出：
        WorkspacePermissionError: 如果 path 不在 root 内。

    这是文件访问的基础安全边界，防止模型使用 `..`、盘符绝对路径等方式
    读取或写入课程工作区外的文件。
    """

    resolved_root = root.resolve()
    resolved_path = path.resolve()
    if resolved_path == resolved_root or resolved_root in resolved_path.parents:
        return resolved_path
    raise WorkspacePermissionError(f"Path is outside workspace: {resolved_path}")


def normalize_safe_command(command: str) -> str:
    """校验 Agent 准备执行的本地命令。

    课程版第一版只允许少量教学需要的命令族：
    python/python3/py、pytest、pip、git、dir、type、ruff。

    模型经常会在命令末尾追加 `2>&1` 或 `| tail -5`。
    前者是为了合并 stderr，后者是 Unix 查看末尾输出的习惯。
    课程版在 Python 中已经捕获 stdout/stderr，也会把完整输出返回给模型，
    所以这里剥离这两个尾部片段，既兼容模型习惯，又不放开任意管道/重定向能力。
    """

    normalized = command.strip()
    normalized = re.sub(r"\s+\|\s*tail\s+-?\d+\s*$", "", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\s+2>&1\s*$", "", normalized)
    lowered = normalized.lower()
    first_word = normalized.split(maxsplit=1)[0].lower() if normalized else ""
    # 课程版只放开和 Python/Git 项目验证相关的命令。
    # 如果未来要允许 npm、mvn、gradle 等命令，应在这里明确加白名单，
    # 同时补充对应的安全测试，而不是直接放开任意 shell。
    allowed_commands = {"python", "python3", "py", "pytest", "pip", "git", "dir", "type", "ruff"}
    if first_word not in allowed_commands:
        raise WorkspacePermissionError(f"Command is not allowed: {command}")

    # shell 操作符会显著扩大命令能力，例如管道、重定向、命令拼接、命令替换。
    # 课程版不允许模型组合复杂 shell 片段，避免绕过上面的命令白名单。
    shell_operators = [
        "&&",
        "||",
        "|",
        "&",
        ";",
        ">",
        "<",
        "`",
        "$(",
        "\n",
        "\r",
    ]
    if any(operator in normalized for operator in shell_operators):
        raise WorkspacePermissionError(f"Blocked shell operator in command: {command}")
    # 这些危险片段即使出现在白名单命令后面，也应直接拒绝。
    # 例如模型生成 `python -c "import os; os.system('del ...')"` 时，仍需要额外防线。
    blocked = [
        "format ",
        "shutdown",
        "restart-computer",
        "remove-item",
        "remove-item -recurse",
        "rm -rf",
        "reg delete",
        "del ",
        "del /s",
        "rmdir ",
        "rmdir /s",
        "cipher /w",
    ]
    if any(token in lowered for token in blocked):
        raise WorkspacePermissionError(f"Blocked dangerous command: {command}")
    return normalized


def ensure_safe_command(command: str) -> None:
    """兼容旧调用方的命令校验函数。

    旧代码只需要“成功或抛异常”，不关心归一化后的命令文本。
    因此这里直接调用 `normalize_safe_command`，如果命令不安全就抛出异常。
    """

    normalize_safe_command(command)


# 可写命令以当前 Windows 用户权限执行，不是操作系统文件沙箱。
# 脚本仍可能访问项目目录以外的文件、网络或用户已经保存的凭据。
WRITE_COMMAND_BOUNDARY = (
    "可写命令以当前 Windows 用户权限执行，不是操作系统文件沙箱。"
    "脚本仍可能访问项目目录以外的文件、网络或用户已经保存的凭据。"
)

_SECRET_ENV_RE = re.compile(
    r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|APIKEY|CREDENTIAL|ASKPASS)",
    re.IGNORECASE,
)
_WRITE_EXECUTABLES = frozenset(
    {
        "python",
        "python3",
        "py",
        "pytest",
        "pip",
        "git",
        "ruff",
        "node",
        "npm",
        "pnpm",
        "yarn",
    }
)
_STATUS_FLAGS = frozenset(
    {
        "--porcelain",
        "--porcelain=v1",
        "-uall",
        "--untracked-files=all",
        "--no-optional-locks",
        "-z",
        "--branch",
        "--short",
        "-b",
        "-s",
    }
)
_DIFF_FLAGS = frozenset(
    {
        "--no-ext-diff",
        "--no-textconv",
        "--stat",
        "--name-status",
        "--name-only",
        "--numstat",
        "--cached",
        "--staged",
        "--no-color",
    }
)
_LOG_FLAGS = frozenset({"--oneline", "--no-color", "--stat", "--name-only", "--name-status"})


def collect_secret_values(source: Mapping[str, str] | None = None) -> list[str]:
    """收集当前环境里的凭据正文，供命令输出脱敏。"""

    env = os.environ if source is None else source
    values = [value for name, value in env.items() if value and _SECRET_ENV_RE.search(name) and len(value) >= 4]
    values.sort(key=len, reverse=True)
    return values


def mask_secrets(text: str, source: Mapping[str, str] | None = None) -> str:
    """把模型密钥和 Git 凭据替换成 ***。日志、事件和工具输出都走这里。"""

    if not text:
        return text
    masked = text
    for secret in collect_secret_values(source):
        masked = masked.replace(secret, "***")
    return masked


def scrub_subprocess_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """去掉模型密钥和 Git 凭据。不注入 askpass。"""

    env = dict(os.environ if source is None else source)
    for name in list(env):
        if _SECRET_ENV_RE.search(name):
            del env[name]
    return env


def permission_mode_for_task_kind(task_kind: str) -> str:
    """coding 与 sync 可写项目，其余任务只读项目。"""

    if task_kind in {"coding", "sync"}:
        return "write"
    if task_kind in {"qa", "inspect", "analysis", "planning", "review"}:
        return "read"
    raise WorkspacePermissionError(f"不支持的任务类型：{task_kind}")


def authorize_command(command: str, *, permission_mode: str) -> list[str]:
    """把命令收成参数数组。只读任务只重建固定的 Git 查询。"""

    if permission_mode not in {"read", "write"}:
        raise WorkspacePermissionError("无效的权限模式。")
    if _has_shell_operator(command):
        raise WorkspacePermissionError("命令包含 shell 控制符。当前执行不使用 shell。")
    try:
        argv = _split_command(command)
    except ValueError as exc:
        raise WorkspacePermissionError("命令格式无效。") from exc
    if not argv:
        raise WorkspacePermissionError("命令不能为空。")
    if permission_mode == "read":
        rebuilt = _read_only_git_argv(argv)
        if rebuilt is None:
            raise WorkspacePermissionError("只读任务不能执行任意命令。")
        return rebuilt
    if argv[0] != Path(argv[0]).name:
        raise WorkspacePermissionError("请使用命令名，不要传入可执行文件路径。")
    program = Path(argv[0]).name.lower().removesuffix(".exe").removesuffix(".cmd")
    if program not in _WRITE_EXECUTABLES:
        raise WorkspacePermissionError("该可执行程序不在本轮允许的命令内。")
    return argv


def _split_command(command: str) -> list[str]:
    """按引号拆开参数。反斜杠保持原样，避免 Windows 路径被吃掉。"""

    lexer = shlex.shlex(command, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    return list(lexer)


def _read_only_git_argv(argv: list[str]) -> list[str] | None:
    program = Path(argv[0]).name.lower().removesuffix(".exe")
    if program != "git" or argv[0] != Path(argv[0]).name or len(argv) < 2:
        return None
    subcommand = argv[1]
    rest = argv[2:]
    # 仓库里的 fsmonitor 和同名 alias 会在这些查询里执行脚本。命令行空值覆盖仓库配置。
    prefix = [
        "git",
        "-c",
        "core.fsmonitor=",
        "-c",
        "alias.status=",
        "-c",
        "alias.diff=",
        "-c",
        "alias.log=",
        "--no-optional-locks",
    ]
    if subcommand == "status":
        if any(arg not in _STATUS_FLAGS for arg in rest):
            return None
        return [*prefix, "status", *rest]
    if subcommand == "diff":
        paths: list[str] = []
        flags: list[str] = []
        for arg in rest:
            if arg in _DIFF_FLAGS:
                flags.append(arg)
                continue
            if arg.startswith("-") or _unsafe_git_path(arg):
                return None
            paths.append(arg)
        return [*prefix, "diff", "--no-ext-diff", "--no-textconv", *flags, *paths]
    if subcommand == "log":
        limit: str | None = None
        flags: list[str] = []
        index = 0
        while index < len(rest):
            arg = rest[index]
            if arg in _LOG_FLAGS:
                flags.append(arg)
                index += 1
                continue
            if arg == "-n" and index + 1 < len(rest) and _log_limit(rest[index + 1]):
                limit = rest[index + 1]
                index += 2
                continue
            if arg.startswith("-n") and _log_limit(arg[2:]):
                limit = arg[2:]
                index += 1
                continue
            return None
        return [*prefix, "log", "-n", limit or "20", *flags]
    return None


def _log_limit(value: str) -> bool:
    return value.isdigit() and 1 <= int(value) <= 100


def _unsafe_git_path(value: str) -> bool:
    if value.startswith("/") or value.startswith("\\") or PureWindowsPath(value).is_absolute():
        return True
    return ".." in PureWindowsPath(value).parts


def _has_shell_operator(command: str) -> bool:
    quote: str | None = None
    index = 0
    while index < len(command):
        char = command[index]
        if quote is not None:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in {'"', "'"}:
            quote = char
            index += 1
            continue
        if char in "&|;<>`\n\r" or command.startswith("$(", index):
            return True
        index += 1
    return False


_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


def ensure_safe_git_branch(branch: str) -> str:
    """校验 Git 分支名是否安全。

    分支名通常由 Agent 根据任务自动生成或拼接。进入 shell 前必须限制字符集，
    防止出现命令注入、路径穿越、Git 特殊引用语法等问题。
    """

    if not _BRANCH_RE.fullmatch(branch):
        raise WorkspacePermissionError(f"Invalid git branch name: {branch}")
    if ".." in branch or branch.endswith("/") or branch.endswith(".lock") or "@{" in branch:
        raise WorkspacePermissionError(f"Invalid git branch name: {branch}")
    return branch


def ensure_safe_git_message(message: str) -> str:
    """把模型生成的提交信息归一化为安全的单行 commit message。

    模型经常会生成多行提交说明，甚至包含 JSON 示例中的双引号。
    Git 本身支持复杂 message，但课程版当前通过 Windows shell 执行 git commit，
    所以这里把 message 压缩成单行，并移除 shell 风险字符。
    """

    # 先把所有换行、Tab 和连续空白压缩成单行，避免命令参数被拆成多段。
    normalized = " ".join(message.split())
    # Windows shell 下双引号会影响参数边界，这里替换成单引号，保留语义但降低注入风险。
    normalized = normalized.replace('"', "'")
    # 即使 message 不作为命令本体执行，也会出现在 shell 参数里；
    # 因此把常见 shell 控制符清理掉，避免意外改变 git commit 命令结构。
    for token in ["&", "|", ";", "<", ">", "`", "$("]:
        normalized = normalized.replace(token, " ")
    normalized = " ".join(normalized.split())
    # 给空 message 一个稳定兜底值，避免 Git 因提交信息为空而失败。
    if not normalized:
        return "LX-AICODING generated changes"
    # 控制长度，避免模型生成超长 message 影响日志可读性或命令行参数长度。
    return normalized[:200]
