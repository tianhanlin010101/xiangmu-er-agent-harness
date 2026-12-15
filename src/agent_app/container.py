"""全项目唯一构造 Deps 的地方。只做装配，不跑图。

用途：从 Settings 拼出模型、工具、记忆程序，交给图使用。
输入：可选 Settings（默认读 .env）；可选已有模型（测试可注入假模型）。
输出：冻结的 Deps。POSTGRES_DSN 连不上时长期记忆空存储；指标查询由 semantic_gate 走 SemanticLayer，不挂进 agent 工具。
"""

from __future__ import annotations

import logging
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
from agent_app.skills import SkillLibrary
from agent_app.tasks.store import build_task_store
from agent_app.tools.builtin import BUILTIN_TOOLS

logger = logging.getLogger(__name__)


def _knowledge_tools(settings: Settings):
    if not settings.kb_ids.strip():
        return tuple(BUILTIN_TOOLS)
    from agent_app.knowledge.factory import build_retriever, parse_kb_ids
    from agent_app.tools.kb_search import make_kb_tool

    kb_ids = parse_kb_ids(settings.kb_ids)
    if not kb_ids:
        return tuple(BUILTIN_TOOLS)
    retriever = build_retriever(settings)
    if retriever is None:
        logger.warning("KB_IDS 已配置但 POSTGRES_DSN 为空，知识库检索未启用。")
        return tuple(BUILTIN_TOOLS)
    return (*BUILTIN_TOOLS, make_kb_tool(retriever, kb_ids))


def _agent_tools(settings: Settings, skills: SkillLibrary):
    tools = _knowledge_tools(settings)
    root = settings.skills_root
    if root is not None and root.is_dir() and any(root.glob("*/SKILL.md")):
        from agent_app.tools.skill import make_skill_tool

        tools = (*tools, make_skill_tool(skills))
    return tools


def _start_mcp(settings: Settings):
    if not settings.mcp_config.strip():
        return (), None
    from agent_app.config import load_env_values
    from agent_app.mcp import McpHost, load_mcp_servers

    servers = tuple(
        server
        for server in load_mcp_servers(settings.mcp_config_path, load_env_values())
        if server.tools
    )
    if not servers:
        return (), None
    host = McpHost(servers)
    try:
        mcp_tools = host.start()
    except Exception:
        host.close()
        raise
    if not mcp_tools:
        host.close()
        return (), None
    return mcp_tools, host


def build_deps(settings: Settings | None = None, model=None) -> Deps:
    """用途：装配依赖袋。输入：Settings（可空则读 .env）、可选已有模型。输出：冻结 Deps。"""
    resolved = settings if settings is not None else load_settings()
    host = None
    try:
        resolved_model = model if model is not None else make_model(resolved)
        semantics = build_semantic_layer(resolved)
        skills = SkillLibrary(resolved.skills_root)
        tools = _agent_tools(resolved, skills)
        mcp_tools, host = _start_mcp(resolved)
        tools = (*tools, *mcp_tools)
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
            skills=skills,
            checkpointer=build_checkpointer(resolved),
            task_store=build_task_store(resolved),
            mcp_host=host,
        )
    except Exception:
        if host is not None:
            host.close()
        raise
