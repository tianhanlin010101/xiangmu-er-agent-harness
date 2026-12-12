"""装配 react 图并注册到工厂。

用途：定义「用记忆 → 语义硬路由 / 普通 ReAct」循环，不含记忆写入。
输入：Deps（模型、工具、MemoryCurator、SemanticLayer、可选 CheckpointerRuntime）。
输出：CompiledGraph。
拓扑：START → memory_gate → semantic_gate → metric_query|clarify|refuse|agent
澄清：clarify → wait_choice（interrupt）→ apply_choice → 查数/再澄清/拒答
"""

from functools import partial

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph as CompiledGraph

from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.graph.nodes import call_model, call_tools, memory_gate, should_continue
from agent_app.graph.semantic import (
    answer_metric,
    apply_choice,
    clarify,
    metric_query,
    refuse,
    route_after_clarify,
    route_apply,
    route_metric_result,
    route_semantic,
    semantic_gate,
    wait_choice,
)
from agent_app.graph.state import AgentState


@AgentFactory.register("react")
def build_react(deps: Deps) -> CompiledGraph:
    """用途：编译 react 图。输入：Deps。输出：可 invoke 的图。"""
    g = StateGraph(AgentState)
    g.add_node("memory_gate", partial(memory_gate, deps=deps))
    g.add_node("semantic_gate", partial(semantic_gate, deps=deps))
    g.add_node("metric_query", partial(metric_query, deps=deps))
    g.add_node("answer", partial(answer_metric, deps=deps))
    g.add_node("clarify", clarify)
    g.add_node("wait_choice", wait_choice)
    g.add_node("apply_choice", partial(apply_choice, deps=deps))
    g.add_node("refuse", refuse)
    g.add_node("agent", partial(call_model, deps=deps))
    g.add_node("tools", partial(call_tools, deps=deps))

    g.add_edge(START, "memory_gate")
    g.add_edge("memory_gate", "semantic_gate")
    g.add_conditional_edges(
        "semantic_gate",
        route_semantic,
        {
            "metric": "metric_query",
            "ambiguous": "clarify",
            "none": "refuse",
            "general": "agent",
        },
    )
    g.add_conditional_edges(
        "metric_query",
        route_metric_result,
        {"ok": "answer", "error": "refuse"},
    )
    g.add_conditional_edges(
        "clarify",
        partial(route_after_clarify, deps=deps),
        {"wait": "wait_choice", "end": END},
    )
    g.add_edge("wait_choice", "apply_choice")
    g.add_conditional_edges(
        "apply_choice",
        route_apply,
        {
            "metric": "metric_query",
            "ambiguous": "clarify",
            "none": "refuse",
        },
    )
    g.add_edge("answer", END)
    g.add_edge("refuse", END)
    g.add_conditional_edges("agent", should_continue, {"tools": "tools", "end": END})
    g.add_edge("tools", "agent")
    return g.compile(
        checkpointer=deps.checkpointer.saver if deps.checkpointer else None
    )
