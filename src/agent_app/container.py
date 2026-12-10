"""全项目唯一构造 Deps 的地方。只做装配。"""

from types import MappingProxyType

import httpx

from agent_app.config import Settings, load_settings
from agent_app.data.cache import Cache
from agent_app.data.db import make_engine
from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.llm.factory import make_model
from agent_app.tools.builtin import BUILTIN_TOOLS
from agent_app.tools.ecommerce import READ_TOOLSETS

_GRAPH_CACHE: dict[tuple[int, str], object] = {}


def build_deps(settings: Settings | None = None, model=None) -> Deps:
    resolved = settings if settings is not None else load_settings()
    resolved_model = model if model is not None else make_model(resolved)
    toolsets = {"builtin": tuple(BUILTIN_TOOLS), **{k: tuple(v) for k, v in READ_TOOLSETS.items()}}
    tool_map = {}
    for group in toolsets.values():
        for item in group:
            tool_map[item.name] = item
    api = httpx.Client(timeout=resolved.llm_timeout)
    return Deps(
        settings=resolved,
        model=resolved_model,
        toolsets=MappingProxyType(toolsets),
        tool_map=MappingProxyType(tool_map),
        db=make_engine(resolved),
        api=api,
        cache=Cache(),
    )


def get_graph(name: str, deps: Deps):
    key = (id(deps), name)
    graph = _GRAPH_CACHE.get(key)
    if graph is None:
        graph = AgentFactory.create(name, deps)
        _GRAPH_CACHE[key] = graph
    return graph
