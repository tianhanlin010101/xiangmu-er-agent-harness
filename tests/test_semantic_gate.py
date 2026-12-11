from dataclasses import replace

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import metric_query, route_metric_result, semantic_gate
from agent_app.memory.models import Turn
from agent_app.semantic.executor import FakeRunner, NullRunner
from agent_app.semantic.layer import SemanticLayer, build_semantic_layer
from agent_app.semantic.models import Metric, Provenance
from agent_app.semantic.registry import MetricRegistry

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="gate-s", request_id="r")


def _deps(**settings_kw):
    settings = Settings(llm_api_key="sk-test", postgres_dsn="", **settings_kw)
    deps = build_deps(settings, model=object())
    layer = build_semantic_layer(
        settings, runner=FakeRunner([{"month": "2026-11-01", "value": 7800}])
    )
    return replace(deps, semantics=layer)


def _gate(text: str, deps=None, ctx: RunContext = CTX) -> dict:
    deps = deps or _deps()
    state = {"messages": [HumanMessage(content=text)]}
    config: RunnableConfig = {"configurable": {"ctx": ctx}}
    return semantic_gate(state, config, deps=deps)


def test_income_is_ambiguous() -> None:
    out = _gate("上月收入多少")
    assert out["semantic_route"] == "ambiguous"
    ids = {item["metric_id"] for item in out["metric_candidates"]}
    assert ids == {"revenue.gmv", "revenue.signed", "revenue.confirmed", "revenue.cash"}
    assert out["semantic_period"] == "last_month"
    assert out["semantic_period_assumed"] is False


def test_signed_is_metric() -> None:
    out = _gate("签收收入")
    assert out["semantic_route"] == "metric"
    assert out["metric_id"] == "revenue.signed"
    assert out["semantic_period_assumed"] is True


def test_signed_sentence_last_month() -> None:
    out = _gate("上月签收收入是多少")
    assert out["semantic_route"] == "metric"
    assert out["metric_id"] == "revenue.signed"
    assert out["semantic_period"] == "last_month"
    assert out["semantic_period_assumed"] is False


def test_signed_this_month() -> None:
    out = _gate("本月签收收入")
    assert out["semantic_route"] == "metric"
    assert out["semantic_period"] == "this_month"


def test_yingshou_is_ambiguous() -> None:
    out = _gate("营收")
    assert out["semantic_route"] == "ambiguous"
    ids = {item["metric_id"] for item in out["metric_candidates"]}
    assert ids == {"revenue.signed", "revenue.confirmed"}


def test_profit_is_none() -> None:
    out = _gate("利润是多少")
    assert out["semantic_route"] == "none"
    assert "没有找到认证指标" in out["semantic_refuse_reason"]


def test_last_year_refused_before_find() -> None:
    out = _gate("去年收入")
    assert out["semantic_route"] == "none"
    assert "暂不支持" in out["semantic_refuse_reason"]
    assert out["metric_candidates"] == []


def test_metric_id_exact() -> None:
    out = _gate("revenue.signed")
    assert out["semantic_route"] == "metric"
    assert out["metric_id"] == "revenue.signed"


def test_draft_id_is_none() -> None:
    deps = _deps()
    draft = Metric(
        id="revenue.draft",
        name="草稿",
        definition="暂未认证",
        status="draft",
        owner="finance",
        order_scope="signed",
        time_field="signed_at",
        refund_policy="deduct",
        sql="select 1 as value from t where tenant_id = %(tenant_id)s and store_id = %(store_id)s",
        provenance=Provenance(),
    )
    layer = SemanticLayer(
        MetricRegistry([*deps.semantics.all(), draft]),
        FakeRunner(),
    )
    deps = replace(deps, semantics=layer)
    out = _gate("revenue.draft", deps=deps)
    assert out["semantic_route"] == "none"
    assert "未认证" in out["semantic_refuse_reason"]


def test_hello_is_general() -> None:
    assert _gate("你好")["semantic_route"] == "general"


def test_create_order_is_general() -> None:
    assert _gate("怎么创建订单")["semantic_route"] == "general"


def test_calculator_question_is_general() -> None:
    assert _gate("12*(3+4) 等于多少")["semantic_route"] == "general"


def test_semantic_disabled_is_general() -> None:
    out = _gate("上月收入多少", deps=_deps(semantic_enabled=False))
    assert out["semantic_route"] == "general"


def test_period_inherited_from_history() -> None:
    deps = _deps()
    deps.memory.short_term.add(
        CTX.session_id, Turn(human="本月收入多少", ai="请选择一个口径")
    )
    out = _gate("签收收入", deps=deps)
    assert out["semantic_route"] == "metric"
    assert out["semantic_period"] == "this_month"
    assert out["semantic_period_assumed"] is False


def test_metric_query_no_database() -> None:
    deps = _deps()
    deps = replace(
        deps,
        semantics=SemanticLayer(deps.semantics.registry, NullRunner()),
    )
    state = {
        "messages": [HumanMessage(content="签收收入")],
        "metric_id": "revenue.signed",
        "semantic_period": "last_month",
    }
    config: RunnableConfig = {"configurable": {"ctx": CTX}}
    out = metric_query(state, config, deps=deps)
    assert out["metric_error"] == "数据库不可用。"
    assert route_metric_result(out) == "error"
