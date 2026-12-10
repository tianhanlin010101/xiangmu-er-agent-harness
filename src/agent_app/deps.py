"""依赖契约。进程级 Deps 与请求级 RunContext。"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from sqlalchemy.engine import Engine

from agent_app.config import Settings
from agent_app.data.cache import Cache


@dataclass(frozen=True)
class RunContext:
    tenant_id: str
    store_id: str
    operator_id: str
    role: str
    permissions: frozenset[str]
    request_id: str
    session_id: str
    tz: str = "Asia/Shanghai"


@dataclass(frozen=True)
class Deps:
    settings: Settings
    model: BaseChatModel
    toolsets: Mapping[str, tuple[BaseTool, ...]]
    tool_map: Mapping[str, BaseTool]
    db: Engine
    api: httpx.Client
    cache: Cache

    def __post_init__(self) -> None:
        if not isinstance(self.tool_map, MappingProxyType):
            object.__setattr__(self, "tool_map", MappingProxyType(dict(self.tool_map)))
        frozen_sets = {
            name: tuple(tools) if not isinstance(tools, tuple) else tools
            for name, tools in dict(self.toolsets).items()
        }
        object.__setattr__(self, "toolsets", MappingProxyType(frozen_sets))
