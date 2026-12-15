from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.runnables import RunnableConfig

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import answer_metric

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="am", request_id="r")
CONFIG: RunnableConfig = {"configurable": {"ctx": CTX}}
SIGNED = {
    "metric_id": "revenue.signed",
    "name": "签收收入",
    "definition": "已签收订单的商品金额，扣除退款，不含运费和税",
    "time_range": "2026-11-01 ~ 2026-12-01",
    "rows": [{"month": "2026-11-01", "value": 7800}],
    "caveats": ["退款按原单扣减"],
    "provenance": {
        "source_tables": ["semantic_demo.order_item_fact"],
        "confirmed_by": "finance_owner",
    },
}
STATE = {
    "messages": [HumanMessage(content="签收收入")],
    "metric_result": SIGNED,
}


class LazyModel:
    def invoke(self, messages, config=None, **kwargs):
        return AIMessage(content="上月签收收入 7,800 元。")

    def bind_tools(self, tools, **kwargs):
        return self


class VerboseModel:
    def invoke(self, messages, config=None, **kwargs):
        return AIMessage(
            content=(
                "上月签收收入 7,800 元。\n"
                "口径：签收收入（revenue.signed）\n"
                "结果：7,800\n"
                "定义：已签收订单的商品金额，扣除退款，不含运费和税\n"
                "时间：2026-11-01 ~ 2026-12-01"
            )
        )

    def bind_tools(self, tools, **kwargs):
        return self


class BoomModel:
    def invoke(self, messages, config=None, **kwargs):
        raise RuntimeError("boom")

    def bind_tools(self, tools, **kwargs):
        return self


def _deps(model):
    return build_deps(
        Settings(llm_api_key="sk-test", postgres_dsn="", mcp_config=""),
        model=model,
    )


def test_answer_metric_appends_definition() -> None:
    out = answer_metric(STATE, CONFIG, deps=_deps(LazyModel()))
    text = out["messages"][-1].content
    assert "revenue.signed" in text
    assert "已签收订单的商品金额，扣除退款，不含运费和税" in text
    assert "2026-11-01 ~ 2026-12-01" in text
    assert "结果：7,800" in text


def test_answer_metric_does_not_duplicate() -> None:
    out = answer_metric(STATE, CONFIG, deps=_deps(VerboseModel()))
    text = out["messages"][-1].content
    assert text.count("定义：") == 1
    assert text.count("结果：") == 1


def test_answer_metric_on_model_error_still_has_block() -> None:
    out = answer_metric(STATE, CONFIG, deps=_deps(BoomModel()))
    text = out["messages"][-1].content
    assert "回答生成失败" in text
    assert "revenue.signed" in text
    assert "结果：7,800" in text


def test_answer_metric_appends_truncated_warning() -> None:
    state = {
        "messages": [HumanMessage(content="签收收入")],
        "metric_result": {**SIGNED, "truncated": True},
    }
    out = answer_metric(state, CONFIG, deps=_deps(VerboseModel()))
    text = out["messages"][-1].content
    assert "结果已截断（最多 " in text
    assert "警告：" in text
