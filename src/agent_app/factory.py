"""按名字创建已编译的智能体图。不持有依赖，不做缓存。

用途：注册并取出图构建函数（目前是 react）。
输入：register(name) 收构建函数；create(name, deps) 收依赖袋。
输出：CompiledStateGraph，可 invoke / stream。
"""

from collections.abc import Callable
from typing import ClassVar, TypeVar

from langgraph.graph.state import CompiledStateGraph as CompiledGraph

from agent_app.deps import Deps

Builder = Callable[[Deps], CompiledGraph]
F = TypeVar("F", bound=Builder)


class AgentFactory:
    """用途：名字 → 图。输入：register / create。输出：CompiledGraph。"""

    _registry: ClassVar[dict[str, Builder]] = {}

    @classmethod
    def register(cls, name: str) -> Callable[[F], F]:
        """用途：把构建函数挂到名字上。输入：图类型名。输出：原函数（装饰器）。"""
        def decorator(fn: F) -> F:
            cls._registry[name] = fn
            return fn

        return decorator

    @classmethod
    def create(cls, name: str, deps: Deps) -> CompiledGraph:
        """用途：按名字建图。输入：类型名 + Deps。输出：可执行的 CompiledGraph。"""
        builder = cls._registry.get(name)
        if builder is None:
            raise ValueError(f"未知 agent 类型 {name}，可选：{cls.available()}")
        return builder(deps)

    @classmethod
    def available(cls) -> list[str]:
        """用途：已注册图类型。输入：无。输出：名字列表。"""
        return list(cls._registry)
