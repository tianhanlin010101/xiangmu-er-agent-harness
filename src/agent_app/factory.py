"""名字到构建函数的映射。注册时可声明 toolsets。"""

from collections.abc import Callable
from typing import ClassVar, TypeVar

from langgraph.graph.state import CompiledStateGraph as CompiledGraph

from agent_app.deps import Deps

Builder = Callable[[Deps], CompiledGraph]
F = TypeVar("F", bound=Builder)


class AgentFactory:
    _registry: ClassVar[dict[str, Builder]] = {}
    _toolsets: ClassVar[dict[str, tuple[str, ...]]] = {}

    @classmethod
    def register(cls, name: str, toolsets: tuple[str, ...] = ()) -> Callable[[F], F]:
        def decorator(fn: F) -> F:
            cls._registry[name] = fn
            cls._toolsets[name] = toolsets
            return fn

        return decorator

    @classmethod
    def create(cls, name: str, deps: Deps) -> CompiledGraph:
        builder = cls._registry.get(name)
        if builder is None:
            raise ValueError(f"未知 agent 类型 {name}，可选：{cls.available()}")
        return builder(deps)

    @classmethod
    def available(cls) -> list[str]:
        return list(cls._registry)

    @classmethod
    def toolsets_of(cls, name: str) -> tuple[str, ...]:
        return cls._toolsets.get(name, ())
