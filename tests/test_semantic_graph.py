from dataclasses import replace
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from agent_app.answer import append_metric_card
from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="graph-s", request_id="r")


class FakeModel:
    def invoke(self, messages, config=None, **kwargs):
        for message in messages:
            text = str(getattr(message, "content", "") or "")
            if isinstance(message, SystemMessage) and "认证指标结果" in text:
                return AIMessage(content="上月签收收入 7,800 元。")
        last = messages[-1] if messages else None
        asked = getattr(last, "content", "") if last is not None else ""
        return AIMessage(content=f"（普通）{asked}")

    def bind_tools(self, tools, **kwargs):
        return self


def _deps():
    settings = Settings(
        llm_api_key="sk-test",
        postgres_dsn="",
        memory_enabled=False,
        interrupt_enabled=False,
        skills_dir="",
        mcp_config="",
    )
    deps = build_deps(settings, model=FakeModel())
    layer = build_semantic_layer(
        settings, runner=FakeRunner([{"month": "2026-11-01", "value": 7800}])
    )
    return replace(deps, semantics=layer)


def _invoke(deps, text: str, monkeypatch=None):
    if monkeypatch is not None:
        monkeypatch.setattr(
            "agent_app.graph.semantic.resolve_period",
            lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
        )
    graph = build_react(deps)
    return graph.invoke(
        {"messages": [HumanMessage(content=text)], "memory_recall": False},
        {"configurable": {"ctx": CTX, "thread_id": CTX.session_id}, "recursion_limit": 8},
    )


def _tool_names(messages) -> list[str]:
    return [item.name for item in messages if isinstance(item, ToolMessage)]


def test_tool_map_has_no_semantic_tools() -> None:
    deps = _deps()
    assert set(deps.tool_map) == {"calculator", "now"}


def test_signed_queries_and_card(monkeypatch) -> None:
    deps = _deps()
    result = _invoke(deps, "签收收入", monkeypatch)
    assert result["semantic_route"] == "metric"
    assert "query_metric" in _tool_names(result["messages"])
    last = result["messages"][-1]
    assert "revenue.signed" in last.content
    assert "已签收订单的商品金额，扣除退款，不含运费和税" in last.content
    assert "2026-11-01 ~ 2026-12-01" in last.content
    assert "结果：7,800" in last.content
    shown = append_metric_card(last.content, result["messages"], semantics=deps.semantics)
    assert shown == last.content


def test_memory_stores_definition(monkeypatch) -> None:
    deps = _deps()
    result = _invoke(deps, "签收收入", monkeypatch)
    deps.memory.after_turn(CTX, result["messages"])
    turn = deps.memory.history(CTX)[-1]
    assert "revenue.signed" in turn.ai
    assert "已签收订单的商品金额，扣除退款，不含运费和税" in turn.ai
    assert "7,800" in turn.ai


def test_income_clarifies_without_number() -> None:
    result = _invoke(_deps(), "收入")
    assert result["semantic_route"] == "ambiguous"
    last = result["messages"][-1]
    assert "请选择" in last.content
    assert "7,800" not in last.content
    assert "7800" not in last.content
    assert "query_metric" not in _tool_names(result["messages"])


def test_profit_refuses() -> None:
    result = _invoke(_deps(), "利润是多少")
    assert result["semantic_route"] == "none"
    assert "没有找到认证指标" in result["messages"][-1].content
    assert "query_metric" not in _tool_names(result["messages"])


def test_hello_goes_general() -> None:
    result = _invoke(_deps(), "你好")
    assert result["semantic_route"] == "general"
    assert "query_metric" not in _tool_names(result["messages"])
    assert result["messages"][-1].content.startswith("（普通）")
