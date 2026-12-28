"""工具异常处理中间件。

职责范围：
  本中间件（ToolErrorMiddleware）运行在 LangGraph 的工具调用环节，捕获所有
  工具函数抛出的异常，并将其转换为「模型可读」的结构化错误 ToolMessage。
  这样模型可以把错误当作观察结果继续推理，不会因为某个文件工具路径错误或
  网络请求超时而直接终止整轮 Agent 任务。

为什么要单独做这个：
  1. LangGraph 默认行为：工具抛出异常 → 工具节点报错 → 整轮任务 fail。
     在 FastAPI 后台任务场景里，任务 fail 后前端只能看到一个"任务失败"，
     用户和模型都无法知道原因、无法自行修正。
  2. 本中间件拦截后返回 status="error" 的 ToolMessage，content 里包含：
     - error_type（异常类名，如 FileNotFoundError）
     - error（脱敏后的异常文本）
     - hint（中文修正建议）
     - workspace（当前工作区路径）
     模型读到后可以判断是否路径写错了、是否需要先 ls 再读写、是否需要
     切换命令再试，从而实现一定程度的自主恢复。
配合关系：
  - tool_sanitize.py（SanitizeToolInputsMiddleware）在工具执行前清洗参数，
    减少路径穿越、URL 格式错误等可预防性异常。
  - 本中间件是兜底防线，处理所有未被前置检查挡住的运行时异常。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from agent.backends.local_shell import RunShellBackend
from agent.backends.permissions import WorkspacePermissionError, mask_secrets
from agent.core.cancellation import RunCancelled
from agent.core.process_registry import ProcessCleanupUnconfirmed
from langchain.agents.middleware.types import AgentMiddleware, AgentState
from langchain_core.messages import ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest
from langgraph.types import Command

logger = logging.getLogger("agent.run.middleware.tool_error")


def tool_error_result(
    error: Exception,
    *,
    tool_name: str,
    backend: RunShellBackend,
) -> dict[str, Any]:
    """把未捕获的工具异常转换为结构化结果（字典），供 ToolMessage 序列化。

    本函数不依赖 ToolCallRequest 对象，因此也可以在非中间件场景下单独使用
    （例如单元测试中验证错误格式，或 stream 处理中直接构造错误返回）。

    返回的字典包含以下字段，模型可以通过读取 content 的 JSON 了解失败原因：

      ok          = False      模型或上层调用方通过 !result["ok"] 判断失败
      tool        = "read_file"  发生异常的工具名
      error_type  = "FileNotFoundError"  Python 异常类名，便于程序化判断
      error       = "文件不存在: ..."    脱敏后的异常文本
      workspace   = "E:\\ai_workspace"  当前工作区根路径，辅助模型修正路径
      hint        = "文件不存在。请先调用 ls 确认真实路径..."  中文建议

    异常类型判断逻辑：
      - WorkspacePermissionError：路径穿越，需改用工作区内虚拟路径
      - IsADirectoryError：对目录执行了 read/write，需先 ls 查看内容
      - FileNotFoundError：路径拼写错误或文件已被删除
      - PermissionError：权限不足或被其他进程占用
      - TimeoutError：命令或请求超过超时时间
      - 其他：兜底建议，引导模型先检查目录结构再重试
    """

    # 进入模型上下文和日志前先脱敏，避免 token、密钥出现在错误文本中。
    error_text = mask_secrets(str(error))

    # 按常见异常类型给出可执行的修正建议，帮助模型减少无效重试。
    # 这些提示不会覆盖原异常信息，而是作为额外辅助字段（hint）提供给模型。
    if isinstance(error, WorkspacePermissionError):
        hint = "只能访问当前项目。请使用 '/project' 或 '/project/...' 这样的虚拟路径。"
    elif isinstance(error, IsADirectoryError):
        hint = "当前路径是目录。请先调用 ls（旧工具名 list_files）查看目录内容，再对具体文件调用 read_file 或 write_file。"
    elif isinstance(error, FileNotFoundError):
        hint = "文件不存在。请先调用 ls 确认真实路径，再继续操作。"
    elif isinstance(error, PermissionError):
        hint = "文件系统拒绝访问。请确认路径不是目录、没有被其他程序占用，并改用工作区内具体文件路径。"
    elif isinstance(error, TimeoutError):
        hint = "操作超时。请缩小任务范围，或先用更小的命令检查项目状态。"
    else:
        hint = "工具执行失败。请根据 error 字段调整参数，必要时先读取目录、文件或 Git 状态再重试。"

    return {
        "ok": False,
        "tool": tool_name,
        "error_type": error.__class__.__name__,
        "error": error_text,
        "workspace": str(backend.workspace.root),
        "hint": hint,
    }


def _get_tool_call_id(request: ToolCallRequest) -> str | None:
    """从 ToolCallRequest 中提取 tool_call_id。

    ToolMessage 必须绑定一个 tool_call_id，LangGraph 才能将这条 ToolMessage
    与对应的工具调用配对，否则会抛出"unmatched tool message"错误。

    注意点：
      - request.tool_call 可能是 dict 或 object，取决于 LangChain/LangGraph 版本。
      - 有些非法请求可能没有 id 字段，这里防御式读取，避免错误处理中再次抛错。
      - 返回 None 时，调用方构造的 ToolMessage 会缺失 tool_call_id，模型仍能
        看到错误内容，只是 LangGraph 层面的配对可能异常。
    """

    if isinstance(request.tool_call, dict):
        value = request.tool_call.get("id")
        return value if isinstance(value, str) else None
    return None


def _get_tool_name(request: ToolCallRequest) -> str:
    """从 ToolCallRequest 中提取工具名。

    工具名用于：
      - 日志输出（定位哪个工具出了问题）
      - 错误返回中的 tool 字段（模型了解失败来源）

    读取失败时统一回退为 "unknown_tool"，不影响整体流程。
    """

    if isinstance(request.tool_call, dict):
        name = request.tool_call.get("name")
        return name if isinstance(name, str) and name else "unknown_tool"
    return "unknown_tool"


def _error_tool_message(
    error: Exception,
    *,
    request: ToolCallRequest,
    tool_name: str,
    backend: RunShellBackend,
) -> ToolMessage:
    """把工具异常转换为结构化的 ToolMessage（status="error"）。

    ToolMessage 的 content 是 JSON 序列化的错误详情（由 tool_error_result 生成）。
    模型读取 content 时可以解析出 error_type、error、hint 等字段，自行判断下一步。

    status="error" 的含义：
      LangGraph 中 ToolMessage 默认 status 为空（表示成功）。
      显式设为 "error" 可以让中间件、前端或图结构中其他节点根据 status 做条件判断，
      而不仅仅是靠 content 文本。

    参数：
      error:     原始异常对象。
      request:   触发异常的工具调用请求，用于提取 tool_call_id。
      tool_name: 工具名称（已从 request 中提取，避免重复解析）。
      backend:   RunShellBackend 实例，用于在错误结果中携带 workspace 路径。
    """

    return ToolMessage(
        content=json.dumps(
            tool_error_result(error, tool_name=tool_name, backend=backend),
            ensure_ascii=False,
        ),
        tool_call_id=_get_tool_call_id(request),
        status="error",
    )


class ToolErrorMiddleware(AgentMiddleware):
    """工具异常处理中间件。

    它包装了 LangGraph 工具节点的工具调用过程，捕获所有 throw 的异常，
    并返回 status="error" 的 ToolMessage，把错误信息以结构化 JSON 形式
    交还给模型。

    工作流程：
      Agent 生成工具调用
        → LangGraph 工具节点执行 handler(request)
        → wrap_tool_call / awrap_tool_call 捕获异常
        → _error_tool_message() 构造 status="error" 的 ToolMessage
        → 模型在下一次推理中看到该 ToolMessage，根据 error/hint 字段
          自行判断是否需要修正路径、重试或切换方案

    和 SanitizeToolInputsMiddleware 的关系：
      SanitizeToolInputsMiddleware 在工具调用前清洗参数，阻挡明显非法
      的工具调用（路径穿越、格式错误等），返回 ToolMessage(status="error")。
      本中间件作为第二道防线，捕获运行时异常（文件不存在、网络超时、权限
      拒绝等）。两者配合实现完整的工具调用安全与容错。

    注意：
      - 中间件不区分可恢复和不可恢复异常，全部捕获并返回 ToolMessage。
      - 如果某个异常确实不应该恢复（例如配置错误），可以在模型连续重试
        多次失败后通过 run_limits.py 限制 Agent 运行次数来终止。
    """

    state_schema = AgentState

    def __init__(self, *, backend: RunShellBackend) -> None:
        super().__init__()
        # backend 用于在错误结果中返回当前 workspace 路径（backend.workspace.root），
        # 帮助模型了解自己的工作区根目录，从而修正路径参数的写法。
        self.backend = backend

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        """同步工具调用异常拦截点。

        LangGraph 在每次工具调用前会调用 middleware 的 wrap_tool_call。
        本方法用 try/except 包裹下游 handler 调用，正常返回时不额外处理，
        异常时统一走错误兜底路径。

        参数：
          request: LangGraph 的 ToolCallRequest，包含工具名、参数和调用上下文。
          handler: 下游的调用链，可能是其他 middleware 的 wrap_tool_call，
                   也可能是真正的工具函数。

        返回：
          正常情况：handler 返回的 ToolMessage 或 Command。
          异常情况：status="error" 的 ToolMessage。
        """

        tool_name = _get_tool_name(request)
        try:
            return handler(request)
        except (RunCancelled, ProcessCleanupUnconfirmed):
            raise
        except Exception as exc:  # noqa: BLE001
            # BLE001 被忽略：middleware 的职责就是兜底所有工具异常，
            # 包括那些上层不应该捕获的 Exception 基类异常。
            logger.warning(
                "工具执行异常已被中间件捕获：tool=%s error=%s",
                tool_name, mask_secrets(str(exc)),
            )
            logger.debug("工具异常调试栈：tool=%s", tool_name, exc_info=True)
            return _error_tool_message(exc, request=request, tool_name=tool_name, backend=self.backend)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """异步工具调用异常拦截点。

        与 wrap_tool_call 保持同样的错误兜底语义，覆盖异步工具和
        异步执行链路。LangGraph 在异步运行时会自动选择 awrap 路径。

        实现逻辑与同步版本完全一致，只是 handler 调用使用了 await。

        参数：
          request: LangGraph 的 ToolCallRequest。
          handler: 异步的调用链。

        返回：
          正常情况：handler 返回的 ToolMessage 或 Command。
          异常情况：status="error" 的 ToolMessage。
        """

        tool_name = _get_tool_name(request)
        try:
            return await handler(request)
        except (RunCancelled, ProcessCleanupUnconfirmed):
            raise
        except Exception as exc:  # noqa: BLE001
            # BLE001 被忽略：与同步版本同样的兜底逻辑。
            logger.warning(
                "工具执行异常已被中间件捕获：tool=%s error=%s",
                tool_name, mask_secrets(str(exc)),
            )
            logger.debug("工具异常调试栈：tool=%s", tool_name, exc_info=True)
            return _error_tool_message(exc, request=request, tool_name=tool_name, backend=self.backend)
