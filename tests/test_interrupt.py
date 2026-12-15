from dataclasses import replace
from datetime import date

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.types import Command

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.memory.pairing import extract_turn
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="hitl-s", request_id="r")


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


def _deps(**settings_kw):
    values = {
        "llm_api_key": "sk-test",
        "postgres_dsn": "",
        "memory_enabled": False,
        "checkpointer": "memory",
        "interrupt_enabled": True,
        "mcp_config": "",
    }
    values.update(settings_kw)
    settings = Settings(**values)
    deps = build_deps(settings, model=FakeModel())
    layer = build_semantic_layer(
        settings, runner=FakeRunner([{"month": "2026-11-01", "value": 7800}])
    )
    return replace(deps, semantics=layer)


def _config(thread_id: str = "interrupt-1"):
    return {
        "configurable": {"ctx": CTX, "thread_id": thread_id},
        "recursion_limit": 8,
    }


def _pin_period(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_app.graph.semantic.resolve_period",
        lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
    )


def _interrupt_value(result) -> dict:
    interrupts = result["__interrupt__"]
    item = interrupts[0]
    return getattr(item, "value", item)


def _pause(graph, text: str, config):
    return graph.invoke(
        {"messages": [HumanMessage(content=text)], "memory_recall": False},
        config,
    )


def _tool_names(messages) -> list[str]:
    return [item.name for item in messages if isinstance(item, ToolMessage)]


def test_income_returns_interrupt_with_four_options() -> None:
    graph = build_react(_deps())
    result = _pause(graph, "收入", _config())
    assert "__interrupt__" in result
    options = _interrupt_value(result)["options"]
    assert len(options) == 4
    assert {item["metric_id"] for item in options} == {
        "revenue.gmv",
        "revenue.signed",
        "revenue.confirmed",
        "revenue.cash",
    }
    assert "请选择" in result["messages"][-1].content
    assert "query_metric" not in _tool_names(result["messages"])


def test_resume_index_uses_first_candidate(monkeypatch) -> None:
    _pin_period(monkeypatch)
    deps = _deps()
    graph = build_react(deps)
    config = _config()
    paused = _pause(graph, "上月收入怎么样", config)
    first_id = _interrupt_value(paused)["options"][0]["metric_id"]
    done = graph.invoke(Command(resume="1"), config)
    assert "__interrupt__" not in done
    last = done["messages"][-1].content
    assert first_id in last
    assert "7,800" in last or "结果：7,800" in last
    assert "query_metric" in _tool_names(done["messages"])


def test_resume_signed_name_and_id(monkeypatch) -> None:
    _pin_period(monkeypatch)
    graph = build_react(_deps())
    for choice in ("签收收入", "revenue.signed"):
        config = _config(f"t-{choice}")
        _pause(graph, "上月收入怎么样", config)
        done = graph.invoke(Command(resume=choice), config)
        last = done["messages"][-1].content
        assert "revenue.signed" in last
        assert "已签收订单的商品金额，扣除退款，不含运费和税" in last
        assert "结果：7,800" in last
        assert done["semantic_period"] == "last_month"


def test_resume_first_label_uses_first_candidate(monkeypatch) -> None:
    _pin_period(monkeypatch)
    graph = build_react(_deps())
    config = _config("first")
    paused = _pause(graph, "收入", config)
    first_id = _interrupt_value(paused)["options"][0]["metric_id"]
    done = graph.invoke(Command(resume="第一个"), config)
    assert first_id in done["messages"][-1].content


def test_resume_income_pauses_again() -> None:
    graph = build_react(_deps())
    config = _config("again")
    _pause(graph, "收入", config)
    again = graph.invoke(Command(resume="收入"), config)
    assert "__interrupt__" in again
    assert "query_metric" not in _tool_names(again["messages"])


def test_resume_cancel_refuses() -> None:
    graph = build_react(_deps())
    config = _config("cancel")
    _pause(graph, "收入", config)
    done = graph.invoke(Command(resume="/cancel"), config)
    assert "__interrupt__" not in done
    assert "已取消" in done["messages"][-1].content
    assert "query_metric" not in _tool_names(done["messages"])


def test_resume_unknown_refuses() -> None:
    graph = build_react(_deps())
    config = _config("xx")
    _pause(graph, "收入", config)
    done = graph.invoke(Command(resume="xx"), config)
    assert "没有在候选口径中匹配到" in done["messages"][-1].content
    assert "query_metric" not in _tool_names(done["messages"])
    assert not str(done["messages"][-1].content).startswith("（普通）")


def test_threads_do_not_mix() -> None:
    graph = build_react(_deps())
    a = _config("thread-a")
    b = _config("thread-b")
    pause_a = _pause(graph, "收入", a)
    pause_b = _pause(graph, "营收", b)
    ids_a = {item["metric_id"] for item in _interrupt_value(pause_a)["options"]}
    ids_b = {item["metric_id"] for item in _interrupt_value(pause_b)["options"]}
    assert len(ids_a) == 4
    assert ids_b == {"revenue.signed", "revenue.confirmed"}
    done_a = graph.invoke(Command(resume="/cancel"), a)
    assert "已取消" in done_a["messages"][-1].content
    still_b = graph.get_state(b)
    assert still_b.next


def test_interrupt_disabled_ends_at_clarify() -> None:
    graph = build_react(_deps(interrupt_enabled=False))
    result = _pause(graph, "收入", _config("off"))
    assert "__interrupt__" not in result
    assert "请选择" in result["messages"][-1].content
    assert "query_metric" not in _tool_names(result["messages"])


def test_checkpointer_none_does_not_error() -> None:
    graph = build_react(_deps(checkpointer="none"))
    result = _pause(graph, "收入", _config("none"))
    assert "__interrupt__" not in result
    assert "请选择" in result["messages"][-1].content


def test_after_turn_keeps_original_question(monkeypatch) -> None:
    _pin_period(monkeypatch)
    deps = _deps()
    graph = build_react(deps)
    config = _config("mem")
    _pause(graph, "上月收入怎么样", config)
    done = graph.invoke(Command(resume="签收收入"), config)
    turn = deps.memory.after_turn(CTX, done["messages"])
    assert turn is not None
    assert turn.human == "上月收入怎么样"
    assert "revenue.signed" in turn.ai
    extracted = extract_turn(done["messages"])
    assert extracted is not None
    assert extracted.human == "上月收入怎么样"
