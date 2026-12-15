"""图节点：召回闸门、调用模型、执行工具、是否继续。

用途：图内只「用记忆」和「回答」。短期/长期写入都在图外 MemoryCurator。
"""

from __future__ import annotations

from typing import Literal

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from agent_app.deps import Deps, RunContext
from agent_app.graph.state import AgentState


def memory_gate(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    """开始节点：决定本次要不要把长期记忆拼进 system prompt。

    输入：state.memory_recall（默认 True）、config.configurable.ctx（租户/店铺/会话）。
    输出：memory_prompt（<memory> 文本或空串）、memory_mode（on/off）。
    调用方关闭召回：graph.invoke({..., "memory_recall": False}, config) 时短期窗口和长期都不注入。
    """
    if not state.get("memory_recall", True):
        return {"memory_prompt": "", "memory_mode": "off", "memory_recall": False}

    ctx = _ctx(config)
    block = deps.memory.recall_block(ctx)
    return {
        "memory_prompt": block,
        "memory_mode": "on" if block else "off",
        "memory_recall": True,
    }


def call_model(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    """用途：调大模型。输入：system + 窗口历史 + 本轮 messages。输出：一条 AIMessage（可能带 tool_calls）。"""
    ctx = _ctx(config)
    system = deps.settings.system_prompt
    block = state.get("memory_prompt") or ""
    if block:
        system = f"{system.rstrip()}\n\n{block}"
    catalog = deps.skills.catalog()
    if catalog:
        system = f"{system.rstrip()}\n\n{catalog}"

    payload = [
        SystemMessage(content=system),
        *deps.memory.messages_for_model(
            ctx,
            list(state["messages"]),
            recall=state.get("memory_recall", True),
        ),
    ]
    ai_message = deps.model.bind_tools(deps.tools).invoke(payload)
    return {"messages": [ai_message]}


def call_tools(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    """用途：执行模型点名的工具。输入：最后一条 AIMessage.tool_calls。输出：ToolMessage 列表。"""
    last = state["messages"][-1]
    messages: list[ToolMessage] = []
    for call in getattr(last, "tool_calls", None) or []:
        name = call["name"]
        call_id = call["id"]
        tool = deps.tool_map.get(name)
        if tool is None:
            messages.append(
                ToolMessage(
                    content=f"错误：未知工具 {name}",
                    tool_call_id=call_id,
                    name=name,
                    status="error",
                )
            )
            continue
        try:
            result = tool.invoke(call.get("args") or {})
        except Exception as exc:  # noqa: BLE001
            messages.append(
                ToolMessage(
                    content=f"错误：{exc}",
                    tool_call_id=call_id,
                    name=name,
                    status="error",
                )
            )
            continue
        messages.append(ToolMessage(content=str(result), tool_call_id=call_id, name=name))
    return {"messages": messages}


def should_continue(state: AgentState) -> Literal["tools", "end"]:
    """用途：有 tool_calls 则去 tools，否则结束。输入：最后一条消息。输出：tools 或 end。"""
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return "end"


def _ctx(config: RunnableConfig) -> RunContext:
    """从 config.configurable.ctx 取出本轮身份。缺少则报错。"""
    try:
        return config["configurable"]["ctx"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("缺少 RunContext，请在 config.configurable.ctx 传入") from exc
