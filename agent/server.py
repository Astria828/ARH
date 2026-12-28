from __future__ import annotations

"""DeepAgents 工厂模块。

这个文件是课程版 Agent 的“装配中心”，负责把模型、工具、子 Agent、
本地文件系统 backend、长期记忆 backend、权限规则、中间件和 checkpoint 串起来。

需要特别注意：
- FastAPI 每一轮任务都会调用 `get_agent()` 取得一个新的 Agent runnable。
- Agent Python 对象不是长期状态容器；真正的会话状态由 LangGraph checkpointer 保存。
- 本地工作区、仓库记忆和工具侧状态由 backend / StoreBackend 负责管理。
"""

import logging
from typing import Any

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.middleware.subagents import GENERAL_PURPOSE_SUBAGENT, SubAgent
from deepagents.middleware.summarization import create_summarization_tool_middleware
from langchain.agents.middleware import ModelCallLimitMiddleware
from langchain_core.language_models import BaseChatModel
from langgraph.graph.state import RunnableConfig

from agent.backends.local_shell import build_run_backend
from agent.backends.permissions import permission_mode_for_task_kind
from agent.core.graph import get_langgraph_store, get_store
from agent.core.middleware import (
    ContextInjectionMiddleware,
    MessageSanitizeMiddleware,
    SanitizeToolInputsMiddleware,
    ToolErrorMiddleware,
)
from agent.core.model import ModelContext, make_main_model
from agent.core.middleware.project_rules import ProjectRulesMiddleware
from agent.core.middleware.run_control import RunControlMiddleware
from agent.core.project_rules import ProjectRules
from agent.core.projects import probe_path_accessible
from agent.core.repo_memory import model_memory_text
from agent.core.settings import ARH_DATA_DIR, SKILLS_DIR
from agent.core.task_intent import FILE_PROPOSAL_TASKS, TaskKind
from agent.prompt import REVIEWER_PROMPT, get_system_prompt
from agent.tools import (
    add_review_finding,
    fetch_url,
    get_review_diff_summary,
    list_review_findings,
    load_default_review_rules,
    read_review_report,
    validate_review_finding_location,
    web_search,
)
from agent.tools.github_tools import visible_github_tools
from agent.tools.file_write import propose_file_write

logger = logging.getLogger(__name__)

# LangGraph 图执行层的最大 super-step 数。它限制的是“图可以走多少步”，
# 不是单纯限制 LLM 调用次数。这里设大一些，避免复杂 coding 任务被图层过早打断。
DEFAULT_RECURSION_LIMIT = 9999

# 模型调用层的保护阈值。它由 ModelCallLimitMiddleware 执行，
# 用来防止 Agent 在工具失败、上下文异常或模型反复决策时无限循环。
MODEL_CALL_RECURSION_LIMIT = 5000

READ_PATHS = [
    path for root in ("/project", "/skills", "/artifacts", "/reviews", "/temp", "/memories")
    for path in (root, f"{root}/**")
]

def graph_loaded_for_execution(config: RunnableConfig) -> bool:
    """判断当前 Agent 是否用于真实执行。

    之前项目 在 LangGraph Server 中会区分“图结构探测”和“真实运行”。
    LX_AICODING 不使用 langgraph dev，但保留这个判断，可以让课程代码结构
    尽量贴近 之前项目，并避免没有 thread_id 时误创建完整工具链。
    """

    configurable = (config or {}).get("configurable") or {}
    return bool(configurable.get("__is_for_execution__", False))


def _business_read_tools() -> list[Any]:
    """主 Agent、Reviewer 和通用子 Agent 共用的本地读取工具。"""

    return [
        web_search,
        fetch_url,
        load_default_review_rules,
        get_review_diff_summary,
        validate_review_finding_location,
        list_review_findings,
        read_review_report,
    ]


def main_agent_tools(task_kind: TaskKind = "qa") -> list[Any]:
    """主 Agent 工具。GitHub 写工具只有在本轮授权被记录后才会出现。"""

    task_tools = [add_review_finding] if task_kind == "review" else []
    if task_kind in FILE_PROPOSAL_TASKS:
        task_tools.append(propose_file_write)
    return [*_business_read_tools(), *task_tools, *visible_github_tools(reviewer=task_kind == "review")]


def reviewer_agent_tools() -> list[Any]:
    """Reviewer 只保留审查和 GitHub 读取，不继承主 Agent 的写工具。"""

    return [
        load_default_review_rules,
        get_review_diff_summary,
        validate_review_finding_location,
        add_review_finding,
        list_review_findings,
        *visible_github_tools(reviewer=True),
    ]


def general_purpose_tools() -> list[Any]:
    """显式声明工具，避免以后主 Agent 挂上写工具时被通用子 Agent 继承。"""

    return [*_business_read_tools(), *visible_github_tools(reviewer=True)]


def _general_purpose_subagent(model: BaseChatModel, rules: ProjectRules, event_sink=None) -> SubAgent:
    """构建 之前项目 风格的通用分析子 Agent。

    子 Agent 只负责阅读、分析、总结和给主 Agent 提供建议。它不能直接修改
    `/project` 下的源码，也不能改 `/skills` 或 `/memories`。
    这样可以让主 Agent 保持最终执行权，降低子 Agent 误改代码的风险。
    """

    return {
        "name": GENERAL_PURPOSE_SUBAGENT["name"],
        "description": GENERAL_PURPOSE_SUBAGENT["description"],
        "system_prompt": (
            "你是 ARH 的本地项目分析子 Agent。"
            "读取当前项目与必要上下文，由主 Agent 决定如何实施。"
            "用中文汇报文件证据和不能确认的事项。"
        ),
        "model": model,
        "tools": general_purpose_tools(),
        "skills": ["/skills/"],
        "middleware": [RunControlMiddleware(event_sink, can_execute=False), ProjectRulesMiddleware(rules)],
        "permissions": [
            FilesystemPermission(
                operations=["read"],
                paths=READ_PATHS,
                mode="allow",
            ),
            FilesystemPermission(
                operations=["write"],
                paths=["/reviews/**", "/temp/**", "/artifacts/**"],
                mode="allow",
            ),
            FilesystemPermission(
                operations=["write"],
                paths=["/project/**", "/skills/**", "/memories/**"],
                mode="deny",
            ),
            FilesystemPermission(
                operations=["read", "write"],
                paths=["/**"],
                mode="deny",
            ),
        ],
    }


def _code_reviewer_subagent(model: BaseChatModel, rules: ProjectRules, event_sink=None) -> SubAgent:
    """构建只读代码审查子 Agent。

    Reviewer 只读本地差异，记录结构化 finding，并输出中文审查报告。
    它不修改项目，也不提交、push 或发布远程评论。
    """

    return {
        "name": "code_reviewer",
        "description": (
            "用于审查本地差异的子 Agent。"
            "它会读取审查规则和变更文件，记录结构化 finding，"
            "最后输出中文审查报告。"
        ),
        "system_prompt": REVIEWER_PROMPT,
        "model": model,
        "tools": reviewer_agent_tools(),
        "skills": ["/skills/"],
        "middleware": [RunControlMiddleware(event_sink, can_execute=False), ProjectRulesMiddleware(rules)],
        "permissions": [
            FilesystemPermission(
                operations=["read"],
                paths=READ_PATHS,
                mode="allow",
            ),
            FilesystemPermission(
                operations=["write"],
                paths=["/reviews/**", "/temp/**"],
                mode="allow",
            ),
            FilesystemPermission(
                operations=["write"],
                paths=["/project/**", "/skills/**", "/memories/**"],
                mode="deny",
            ),
            FilesystemPermission(
                operations=["read", "write"],
                paths=["/**"],
                mode="deny",
            ),
        ],
    }


def _agent_filesystem_permissions() -> list[FilesystemPermission]:
    """兼容旧调用。新装配按任务权限调用 `_permissions_for_mode`。"""

    return _permissions_for_mode("write")


class ProjectRunError(Exception):
    """本轮项目不能装配。code 与 API 错误码一致。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def require_runnable_project(project_id: str) -> dict[str, Any]:
    """执行前重新确认项目仍可用。不读取仓库地址，也不接受调用方传入的根目录。"""

    if not isinstance(project_id, str) or not project_id.strip():
        raise ProjectRunError("invalid_request", "项目 ID 不能为空。")
    project = get_store().get_project(project_id.strip())
    if project is None:
        raise ProjectRunError("not_found", "项目不存在。", {"project_id": project_id})
    if project["status"] != "active":
        raise ProjectRunError(
            "project_archived",
            "项目已归档，不能开始运行。",
            {"project_id": project["project_id"], "status": project["status"]},
        )
    if not probe_path_accessible(str(project["root_path"]), root_path_key=str(project["root_path_key"])):
        raise ProjectRunError(
            "project_path_missing",
            "项目路径不可用，请重新绑定。",
            {"project_id": project["project_id"]},
        )
    return project


def prepare_project_execution(configurable: dict[str, Any]) -> dict[str, Any]:
    """按服务端给出的 project_id、run_id 和 task_kind 创建本轮 Backend。"""

    project_id = configurable.get("project_id")
    run_id = configurable.get("run_id")
    if not isinstance(project_id, str) or not project_id.strip():
        raise ProjectRunError("invalid_request", "本地项目必须由 project_id 指定，不能从仓库地址推导。")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ProjectRunError("invalid_request", "运行 ID 不能为空。")
    project = require_runnable_project(project_id)
    try:
        mode = permission_mode_for_task_kind(_task_kind_from_config(configurable))
    except Exception as exc:
        raise ProjectRunError("invalid_request", str(exc)) from exc
    task_kind = _task_kind_from_config(configurable)
    backend = build_run_backend(
        project_id=project["project_id"],
        project_root=str(project["root_path"]),
        run_id=run_id.strip(),
        task_kind=task_kind,
        data_dir=ARH_DATA_DIR,
        skills_dir=SKILLS_DIR,
        store=get_langgraph_store(),
    )
    return {
        "project": project,
        "permission_mode": mode,
        "task_kind": task_kind,
        "files": backend.files,
        "composite": backend.composite,
        "memory_enabled": backend.memory.enabled,
        "memory_content": model_memory_text(backend.memory),
        "permissions": _permissions_for_mode(mode),
    }


def _task_kind_from_config(configurable: dict[str, Any]) -> TaskKind:
    """从服务端 config 读取任务类型。缺失或非法时保持只读。"""

    value = configurable.get("task_kind", "qa")
    if value in {"coding", "analysis", "planning", "qa", "sync", "inspect", "review"}:
        return value
    return "qa"


def _permissions_for_mode(permission_mode: str) -> list[FilesystemPermission]:
    """声明式权限与 Backend 的读写根一致。只读任务不能写 /project。"""

    write_paths = ["/artifacts/**", "/reviews/**", "/temp/**"]
    if permission_mode == "write":
        write_paths = ["/project/**", *write_paths]
    return [
        FilesystemPermission(operations=["read"], paths=READ_PATHS, mode="allow"),
        FilesystemPermission(operations=["write"], paths=write_paths, mode="allow"),
        FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny"),
        FilesystemPermission(operations=["read", "write"], paths=["/**"], mode="deny"),
    ]


def get_agent(config: RunnableConfig, *, model_context: ModelContext | None = None,
              main_model: BaseChatModel | None = None, event_sink=None):
    """按照 指定 thread 构建 DeepAgent。

    之前项目 的入口是 `async def get_agent(config)`，因为它需要异步解析用户身份、
    远程 sandbox、团队模型配置等。课程版全部使用本地配置，因此这里保留同名
    工厂函数，但实现为同步函数，方便 FastAPI 后台任务直接调用。
    """

    # 复制 config，避免调用方传入的 dict 被 Agent 工厂就地改写。
    config = dict(config or {})
    configurable = dict(config.get("configurable") or {})
    thread_id = configurable.get("thread_id")
    config["configurable"] = configurable
    config["recursion_limit"] = config.get("recursion_limit", DEFAULT_RECURSION_LIMIT)

    if not isinstance(thread_id, str) or not thread_id or not graph_loaded_for_execution(config):
        # 讲课重点：
        # 有些框架或调试脚本会“探测”Agent 图结构，但这不代表要真正执行任务。
        # 这里返回空 Agent，是为了避免没有 thread_id 时就创建 backend、加载工具、
        # 甚至触发文件系统副作用。真实任务必须带 thread_id 且标记执行态。
        logger.info("没有 thread_id 或不是执行态，返回空 Agent")
        return create_deep_agent(system_prompt="", tools=[]).with_config(config)

    if model_context is None:
        raise ProjectRunError("model_not_usable", "执行需要提交时固定的模型档案。")

    # 项目根只来自已登记的 project_id。调用方塞进来的路径和仓库地址不参与装配。
    configurable.pop("project_root", None)
    configurable.pop("root_path", None)
    configurable.pop("repo_url", None)
    prepared = prepare_project_execution(configurable)
    project = prepared["project"]
    task_kind = prepared["task_kind"]
    backend = prepared["files"]
    agent_backend = prepared["composite"]
    rules = ProjectRules(backend.run_workspace)
    configurable["project_id"] = project["project_id"]
    configurable["project_name"] = project["name"]
    configurable["permission_mode"] = prepared["permission_mode"]
    configurable["task_kind"] = task_kind
    configurable["model_capabilities"] = dict(model_context.capabilities)
    langgraph_store = get_langgraph_store()

    def backend_factory(_runtime: object) -> Any:
        # DeepAgents 0.6 uses a factory to combine this executable backend with permissions.
        return agent_backend

    if main_model is None:
        main_model = make_main_model(model_context)

    from agent.core.graph import get_checkpointer

    logger.info("返回带 backend 的 Agent：thread_id=%s task_kind=%s", thread_id, task_kind)
    # 这里是整套 Agent 能力的装配点。讲课时建议从这些参数逐个展开：
    # model 决定推理能力；tools 提供业务动作；system_prompt 提供任务规则；
    # subagents 负责分析委派；backend/permissions 决定文件系统边界；
    # middleware 做上下文注入、消息兼容清洗、参数清洗、上下文压缩和异常恢复；
    # skills 提供任务方法论；
    # checkpointer 保存 LangGraph thread state。
    return create_deep_agent(  # 创建一个Agent
        model=main_model,
        tools=main_agent_tools(task_kind),
        system_prompt=get_system_prompt(task_kind),
        subagents=[
            _general_purpose_subagent(main_model, rules, event_sink),
            _code_reviewer_subagent(main_model, rules, event_sink),
        ],
        backend=backend_factory,
        permissions=prepared["permissions"],
        # 精简对话工具 compact_conversation
        # 你有一个名为 compact_conversation 的工具可用。该工具会刷新你的上下文窗口，以减少上下文膨胀和成本。
        #
        # 在以下情况中应使用该工具：
        #
        # 用户要求转到一个全新的任务，而之前的上下文可能与此无关。
        #
        # 你已经完成结果的提取或合成，不再需要之前的工作上下文时。
        middleware=[
            RunControlMiddleware(event_sink),
            ContextInjectionMiddleware(
                memory_enabled=prepared["memory_enabled"], memory_content=prepared["memory_content"],
            ),
            MessageSanitizeMiddleware(),
            SanitizeToolInputsMiddleware(backend=backend),
            ProjectRulesMiddleware(rules, guard_writes=prepared["permission_mode"] == "write"),
            create_summarization_tool_middleware(main_model, agent_backend),
            ModelCallLimitMiddleware(run_limit=MODEL_CALL_RECURSION_LIMIT, exit_behavior="end"),
            ToolErrorMiddleware(backend=backend),
        ],
        skills=["/skills/"],

        # Checkpoints supply confirmed model context. UI history comes from run_events.
        checkpointer=get_checkpointer(),

        # store 传给 DeepAgents/中间件，主要服务长期记忆等业务数据，不参与前端历史展示。
        store=langgraph_store,
    ).with_config(config)
