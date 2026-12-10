"""agent / tools 节点。权限过滤走 bind，调用时再复核。"""

from typing import Literal

from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from agent_app.deps import Deps, RunContext
from agent_app.graph.state import AgentState
from agent_app.guardrails.envelope import finalize_output
from agent_app.guardrails.limits import check_tool_args
from agent_app.guardrails.permissions import has_permission
from agent_app.obs.logging import log_event, prompt_fingerprint
from agent_app.runtime import reset_scope, set_scope


def call_model(
    state: AgentState,
    config: RunnableConfig,
    *,
    deps: Deps,
    toolset_names: tuple[str, ...],
) -> dict:
    ctx = _ctx(config)
    tools = _allowed_tools(deps, ctx, toolset_names)
    payload = [SystemMessage(content=deps.settings.system_prompt), *state["messages"]]
    log_event(
        trace_id=ctx.request_id,
        tenant=ctx.tenant_id,
        node="agent",
        tool=None,
        ok=True,
        **prompt_fingerprint(deps.settings.system_prompt),
        bound_tools=[item.name for item in tools],
        role=ctx.role,
    )
    model = deps.model.bind_tools(list(tools)) if tools else deps.model
    ai_message = model.invoke(payload)
    return {"messages": [ai_message]}


def call_tools(
    state: AgentState,
    config: RunnableConfig,
    *,
    deps: Deps,
    toolset_names: tuple[str, ...],
) -> dict:
    ctx = _ctx(config)
    last = state["messages"][-1]
    messages: list[ToolMessage] = []
    tokens = set_scope(deps, ctx)
    try:
        for call in getattr(last, "tool_calls", None) or []:
            name = call["name"]
            call_id = call["id"]
            args = call.get("args") or {}
            messages.append(_run_one_tool(name, call_id, args, deps, ctx, toolset_names))
    finally:
        reset_scope(tokens)
    return {"messages": messages}


def should_continue(state: AgentState) -> Literal["tools", "end"]:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools"
    return "end"


def _run_one_tool(
    name: str,
    call_id: str,
    args: dict,
    deps: Deps,
    ctx: RunContext,
    toolset_names: tuple[str, ...],
) -> ToolMessage:
    allowed_names = {item.name for item in _allowed_tools(deps, ctx, toolset_names)}
    if name not in deps.tool_map:
        return ToolMessage(
            content=f"错误：未知工具 {name}",
            tool_call_id=call_id,
            name=name,
            status="error",
        )
    if name not in allowed_names or not has_permission(ctx.permissions, name):
        log_event(
            "error",
            trace_id=ctx.request_id,
            tenant=ctx.tenant_id,
            node="tools",
            tool=name,
            ok=False,
            error="forbidden",
        )
        return ToolMessage(
            content=f"错误：无权调用工具 {name}",
            tool_call_id=call_id,
            name=name,
            status="error",
        )
    limit_error = check_tool_args(name, args, deps.settings)
    if limit_error:
        return ToolMessage(
            content=limit_error,
            tool_call_id=call_id,
            name=name,
            status="error",
        )
    tool = deps.tool_map[name]
    try:
        raw = tool.invoke(args)
        content = finalize_output(name, raw, deps.settings)
        log_event(
            trace_id=ctx.request_id,
            tenant=ctx.tenant_id,
            node="tools",
            tool=name,
            ok=True,
        )
        return ToolMessage(content=content, tool_call_id=call_id, name=name)
    except Exception as exc:
        log_event(
            "error",
            trace_id=ctx.request_id,
            tenant=ctx.tenant_id,
            node="tools",
            tool=name,
            ok=False,
            error=type(exc).__name__,
        )
        return ToolMessage(
            content=f"错误：{exc}",
            tool_call_id=call_id,
            name=name,
            status="error",
        )


def _allowed_tools(deps: Deps, ctx: RunContext, toolset_names: tuple[str, ...]):
    tools = []
    for group in toolset_names:
        for item in deps.toolsets.get(group, ()):
            if has_permission(ctx.permissions, item.name):
                tools.append(item)
    return tools


def _ctx(config: RunnableConfig) -> RunContext:
    try:
        return config["configurable"]["ctx"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("缺少 RunContext，请在 config.configurable.ctx 传入") from exc
