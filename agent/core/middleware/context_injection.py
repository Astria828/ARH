from __future__ import annotations

"""项目上下文注入中间件。

在模型调用时提供项目名称、权限和已启用的项目记忆。项目记忆只进入本次请求。

注意：
1. 这里不修改用户消息，也不替换系统提示词。
2. 注入的是长期上下文摘要。它和项目文件、Git 状态或命令输出冲突时，以工具结果为准。
3. 这里不写入记忆。
"""

from typing import Any

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest
from langchain_core.messages import SystemMessage
from langgraph.config import get_config

from agent.backends.permissions import mask_secrets
from agent.core.repo_memory import PROJECT_MEMORY_VIRTUAL_PATH

# 控制注入到模型上下文中的仓库记忆最大长度。
# 仓库记忆是长期积累内容，如果完全注入，复杂仓库可能会显著增加 token 成本。
# 这里保留前 6000 个字符，足够覆盖项目概览、启动命令、测试命令和关键模块。
MAX_REPO_MEMORY_CHARS = 6000


def build_project_context_notice(
    *,
    project_name: str,
    permission_mode: str,
    memory_content: str | None,
    memory_enabled: bool = True,
    model_capabilities: dict[str, bool] | None = None,
) -> str:
    """告诉模型当前项目、虚拟路径和权限。不包含磁盘路径。"""

    mode_text = "可写项目" if permission_mode == "write" else "只读"
    lines = [
        "【当前项目】",
        f"项目名称：{project_name}",
        "虚拟路径：/project",
        f"权限：{mode_text}",
        "项目规则：按目标路径加载适用的 AGENTS.md。用户明确要求和本轮授权优先。",
    ]
    if model_capabilities is not None:
        labels = {"text": "文本", "streaming": "流式文本", "tools": "流式工具调用"}
        supported = [label for key, label in labels.items() if model_capabilities.get(key)]
        if supported:
            lines.append("本轮模型已验证能力：" + "、".join(supported))
    if permission_mode == "write":
        lines.append("可写命令以当前 Windows 用户权限执行，不是操作系统文件沙箱。")
    if not memory_enabled:
        lines.append("本项目的长期记忆已关闭。")
    elif memory_content:
        trimmed = memory_content.strip()
        if len(trimmed) > MAX_REPO_MEMORY_CHARS:
            trimmed = trimmed[:MAX_REPO_MEMORY_CHARS].rstrip() + "\n\n...（项目记忆已截断）"
        lines += [
            "",
            f"项目记忆（只读）：{PROJECT_MEMORY_VIRTUAL_PATH}",
            "遇到冲突时，以当前项目文件、Git 状态和成功工具结果为准：",
            "",
            mask_secrets(trimmed),
        ]
    else:
        lines.append("本项目尚无可供读取的长期记忆。")
    return "\n".join(lines)


def _project_context_from_config() -> dict[str, Any] | None:
    configurable = get_config().get("configurable", {})
    if not isinstance(configurable, dict):
        return None
    project_id = configurable.get("project_id")
    if not isinstance(project_id, str) or not project_id.strip():
        return None
    project_name = configurable.get("project_name")
    if not isinstance(project_name, str) or not project_name.strip():
        project_name = project_id
    permission_mode = configurable.get("permission_mode")
    if permission_mode not in {"read", "write"}:
        permission_mode = "read"
    capabilities = configurable.get("model_capabilities")
    return {
        "project_id": project_id.strip(),
        "project_name": project_name.strip(),
        "permission_mode": permission_mode,
        "model_capabilities": capabilities if isinstance(capabilities, dict) else None,
    }


class ContextInjectionMiddleware(AgentMiddleware):
    """Keep memory out of persisted graph message state."""

    def __init__(self, *, memory_enabled: bool = True, memory_content: str | None = None) -> None:
        super().__init__()
        self.memory_enabled = memory_enabled
        self.memory_content = memory_content

    def _model_request(self, request: ModelRequest) -> ModelRequest:
        project = _project_context_from_config()
        if project is None:
            return request
        notice = build_project_context_notice(
            project_name=project["project_name"],
            permission_mode=project["permission_mode"],
            memory_content=self.memory_content,
            memory_enabled=self.memory_enabled,
            model_capabilities=project["model_capabilities"],
        )
        blocks = list(request.system_message.content_blocks) if request.system_message else []
        blocks.append({"type": "text", "text": "\n\n" + notice})
        return request.override(system_message=SystemMessage(content_blocks=blocks))

    def wrap_model_call(self, request, handler):
        return handler(self._model_request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._model_request(request))
