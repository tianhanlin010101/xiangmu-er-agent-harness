"""装配 react / ops 图。P1 均为单 ReAct + checkpointer。"""

from functools import partial

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph as CompiledGraph

from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.graph.nodes import call_model, call_tools, should_continue
from agent_app.graph.state import AgentState
from agent_app.memory.checkpointer import make_saver


def _compile_react(deps: Deps, toolset_names: tuple[str, ...]) -> CompiledGraph:
    g = StateGraph(AgentState)
    g.add_node("agent", partial(call_model, deps=deps, toolset_names=toolset_names))
    g.add_node("tools", partial(call_tools, deps=deps, toolset_names=toolset_names))
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", should_continue, {"tools": "tools", "end": END})
    g.add_edge("tools", "agent")
    return g.compile(checkpointer=make_saver())


@AgentFactory.register("react", toolsets=("builtin",))
def build_react(deps: Deps) -> CompiledGraph:
    return _compile_react(deps, ("builtin",))


@AgentFactory.register("ops", toolsets=("order", "sku", "report", "knowledge"))
def build_ops(deps: Deps) -> CompiledGraph:
    return _compile_react(deps, ("order", "sku", "report", "knowledge"))
