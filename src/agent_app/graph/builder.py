"""装配 react 图并注册到工厂。

用途：定义「用记忆 → 想 → 调工具」循环，不含记忆写入。
输入：Deps（模型、工具、MemoryCurator）。
输出：CompiledGraph。
拓扑：START → memory_gate → agent ⇄ tools → END
"""

from functools import partial

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph as CompiledGraph

from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.graph.nodes import call_model, call_tools, memory_gate, should_continue
from agent_app.graph.state import AgentState


@AgentFactory.register("react")
def build_react(deps: Deps) -> CompiledGraph:
    """用途：编译 react 图。输入：Deps。输出：可 invoke 的图。"""
    g = StateGraph(AgentState)
    g.add_node("memory_gate", partial(memory_gate, deps=deps))
    g.add_node("agent", partial(call_model, deps=deps))
    g.add_node("tools", partial(call_tools, deps=deps))

    g.add_edge(START, "memory_gate")
    g.add_edge("memory_gate", "agent")
    g.add_conditional_edges("agent", should_continue, {"tools": "tools", "end": END})
    g.add_edge("tools", "agent")
    return g.compile()
