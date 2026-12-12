"""全项目唯一构造 Deps 的地方。只做装配，不跑图。

用途：从 Settings 拼出模型、工具、记忆程序，交给图使用。
输入：可选 Settings（默认读 .env）；可选已有模型（测试可注入假模型）。
输出：冻结的 Deps。POSTGRES_DSN 连不上时长期记忆空存储；指标查询由 semantic_gate 走 SemanticLayer，不挂进 agent 工具。
"""

from __future__ import annotations

from types import MappingProxyType

from agent_app.checkpoint.runtime import build_checkpointer
from agent_app.config import Settings, load_settings
from agent_app.deps import Deps
from agent_app.llm.factory import make_model
from agent_app.memory.curator import MemoryCurator
from agent_app.memory.long_term import build_store
from agent_app.memory.short_term import ShortTermMemory
from agent_app.memory.short_term_store import build_short_store
from agent_app.semantic.layer import build_semantic_layer
from agent_app.tasks.store import build_task_store
from agent_app.tools.builtin import BUILTIN_TOOLS


def build_deps(settings: Settings | None = None, model=None) -> Deps:
    """用途：装配依赖袋。输入：Settings（可空则读 .env）、可选已有模型。输出：冻结 Deps。"""
    resolved = settings if settings is not None else load_settings()
    resolved_model = model if model is not None else make_model(resolved)
    semantics = build_semantic_layer(resolved)
    tools = tuple(BUILTIN_TOOLS)
    tool_map = MappingProxyType({tool.name: tool for tool in tools})
    memory = MemoryCurator(
        settings=resolved,
        store=build_store(resolved.postgres_dsn),
        model=resolved_model,
        short_term=ShortTermMemory(resolved.window_turns),
        short_store=build_short_store(resolved.postgres_dsn),
    )
    return Deps(
        settings=resolved,
        model=resolved_model,
        tools=tools,
        tool_map=tool_map,
        memory=memory,
        semantics=semantics,
        checkpointer=build_checkpointer(resolved),
        task_store=build_task_store(resolved),
    )
