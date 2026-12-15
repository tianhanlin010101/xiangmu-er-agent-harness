"""依赖契约。只定义类型，不在这里构造对象。

用途：把「这一轮是谁、用哪些依赖」说清楚，图节点和记忆程序都从这里取数。
输入：由 container.build_deps 填好的 Settings / 模型 / 工具 / MemoryCurator。
输出：冻结的 RunContext（一轮请求身份）和 Deps（整图共享依赖）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from agent_app.config import Settings

if TYPE_CHECKING:
    from agent_app.checkpoint.runtime import CheckpointerRuntime
    from agent_app.mcp import McpHost
    from agent_app.memory.curator import MemoryCurator
    from agent_app.semantic.layer import SemanticLayer
    from agent_app.skills import SkillLibrary
    from agent_app.tasks.store import TaskStore


@dataclass(frozen=True)
class RunContext:
    """一轮请求的身份。

    用途：隔离记忆。长期按 tenant+store 共享，短期按 session_id。
    输入：CLI --tenant/--store/--session。输出：随 config.configurable.ctx 传入图。
    """

    tenant_id: str
    store_id: str
    session_id: str
    request_id: str
    operator_id: str = "cli"


@dataclass(frozen=True)
class Deps:
    """图和记忆程序共用的依赖袋。

    用途：节点只读这里，不自己 new 模型或连库。
    输入：build_deps 填入 settings / model / tools / memory。
    输出：整次进程共享的冻结对象。
    """

    settings: Settings
    model: BaseChatModel
    tools: tuple[BaseTool, ...]
    tool_map: Mapping[str, BaseTool]
    memory: MemoryCurator
    semantics: SemanticLayer
    skills: SkillLibrary
    checkpointer: CheckpointerRuntime | None = None
    task_store: TaskStore | None = None  # build_deps 必填；测试可注入 FakeTaskStore
    mcp_host: McpHost | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.tools, tuple):
            raise TypeError("Deps.tools 必须是 tuple")
        if not isinstance(self.tool_map, MappingProxyType):
            object.__setattr__(self, "tool_map", MappingProxyType(dict(self.tool_map)))
