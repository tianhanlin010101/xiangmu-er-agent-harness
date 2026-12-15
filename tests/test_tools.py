"""工具契约与 ReAct 工具循环测试。输入：假模型脚本与真实工具。输出：离线断言。"""

from __future__ import annotations

from dataclasses import replace
from types import MappingProxyType

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.tools.builtin import calculator

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="tools-s", request_id="r")
CONFIG = {
    "configurable": {"ctx": CTX, "thread_id": CTX.session_id},
    "recursion_limit": 8,
}


class ScriptedModel:
    """按脚本返回 AIMessage；记录绑定工具名和模型调用次数。"""

    def __init__(self, replies: list[AIMessage]) -> None:
        self.replies = list(replies)
        self.calls = 0
        self.bound_tool_names: list[str] = []

    def invoke(self, messages, config=None, **kwargs):
        self.calls += 1
        assert self.replies, "脚本用尽：疑似多跑了一轮"
        return self.replies.pop(0)

    def bind_tools(self, tools, **kwargs):
        self.bound_tool_names = [item.name for item in tools]
        return self


def _tool_call(name: str, args: dict | None = None) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args or {}, "id": "call-1", "type": "tool_call"}
        ],
    )


def _deps(model):
    settings = Settings(
        llm_api_key="sk-test",
        postgres_dsn="",
        memory_enabled=False,
        interrupt_enabled=False,
        skills_dir="",
        mcp_config="",
    )
    return build_deps(settings, model=model)


def _invoke(deps, text: str = "你好"):
    return build_react(deps).invoke(
        {"messages": [HumanMessage(content=text)], "memory_recall": False},
        CONFIG,
    )


def test_calculator_evaluates_expression() -> None:
    assert calculator.invoke({"expression": "12*(3+4)"}) == "84"


def test_calculator_rejects_code() -> None:
    result = calculator.invoke({"expression": "__import__('os').system('echo hi')"})
    assert result.startswith("错误：")


def test_calculator_rejects_zero_division() -> None:
    assert calculator.invoke({"expression": "1/0"}).startswith("错误：")


def test_calculator_rejects_huge_power() -> None:
    assert calculator.invoke({"expression": "9**9**9"}).startswith("错误：")


def test_tool_loop_runs_agent_tools_agent() -> None:
    model = ScriptedModel(
        [
            _tool_call("calculator", {"expression": "12*(3+4)"}),
            AIMessage(content="答案是 84。"),
        ]
    )
    graph = build_react(_deps(model))
    updates = list(
        graph.stream(
            {
                "messages": [HumanMessage(content="12*(3+4) 等于多少")],
                "memory_recall": False,
            },
            CONFIG,
            stream_mode="updates",
        )
    )

    nodes = [next(iter(chunk)) for chunk in updates if next(iter(chunk)) in {"agent", "tools"}]
    assert nodes == ["agent", "tools", "agent"]

    tool_message = next(
        message
        for chunk in updates
        if "tools" in chunk
        for message in chunk["tools"]["messages"]
    )
    assert tool_message.name == "calculator"
    assert tool_message.content == "84"
    assert tool_message.tool_call_id == "call-1"
    assert model.calls == 2
    assert model.bound_tool_names == ["calculator", "now"]


def test_unknown_tool_returns_error_and_continues() -> None:
    model = ScriptedModel([_tool_call("no_such_tool"), AIMessage(content="无法调用该工具。")])
    result = _invoke(_deps(model))

    tool_messages = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].tool_call_id == "call-1"
    assert tool_messages[0].status == "error"
    assert "未知工具" in tool_messages[0].content
    assert result["messages"][-1].content == "无法调用该工具。"


@tool
def exploding_tool() -> str:
    """测试用工具：总是抛异常。"""
    raise RuntimeError("boom")


def test_tool_exception_becomes_error_message() -> None:
    model = ScriptedModel(
        [_tool_call("exploding_tool"), AIMessage(content="工具失败了。")]
    )
    deps = replace(
        _deps(model),
        tools=(exploding_tool,),
        tool_map=MappingProxyType({"exploding_tool": exploding_tool}),
    )
    result = _invoke(deps)

    tool_messages = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert len(tool_messages) == 1
    assert tool_messages[0].status == "error"
    assert "boom" in tool_messages[0].content
    assert result["messages"][-1].content == "工具失败了。"
