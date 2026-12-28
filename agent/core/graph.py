from __future__ import annotations

from threading import Lock

from agent.core.persistence import make_checkpointer, make_langgraph_store
from agent.core.settings import CHECKPOINT_DB_PATH, LANGGRAPH_STORE_DB_PATH, STORE_DB_PATH
from agent.store import LocalSqliteStore

_store: LocalSqliteStore | None = None
_store_lock = Lock()
_graph_resources_lock = Lock()
_checkpointer = None
_langgraph_store = None


def get_store() -> LocalSqliteStore:
    """获取业务 SQLite Store。

    Store 保存项目、会话、运行等业务数据。路径从 ARH 数据目录派生。
    它和 LangGraph checkpoint 是两套数据：
    - Store 面向页面和业务查询。
    - Checkpoint 面向 Agent 的 thread state 和消息历史恢复。
    """

    global _store
    with _store_lock:
        if _store is None:
            _store = LocalSqliteStore(STORE_DB_PATH)
        return _store


def get_checkpointer():
    """获取 LangGraph SQLite checkpointer。

    checkpointer 负责保存 Agent 运行过程中的 messages、工具调用状态和 thread state。
    Checkpoint 写入 ARH 数据目录中的 checkpoints.sqlite。
    """

    global _checkpointer
    with _graph_resources_lock:
        if _checkpointer is None:
            _checkpointer = make_checkpointer(CHECKPOINT_DB_PATH)
        return _checkpointer


def get_langgraph_store():
    """获取 DeepAgents StoreBackend 使用的 LangGraph SQLite Store。

    业务数据仍然写入 `store.sqlite`，checkpoint 仍然写入 `checkpoints.sqlite`。
    这里的 store 专门服务 `/memories/...` 长期记忆文件，内部表结构由
    LangGraph Store 自己创建和维护。
    """

    global _langgraph_store
    with _graph_resources_lock:
        if _langgraph_store is None:
            _langgraph_store = make_langgraph_store(LANGGRAPH_STORE_DB_PATH)
        return _langgraph_store
