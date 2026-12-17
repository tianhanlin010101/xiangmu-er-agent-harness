from dataclasses import replace
from datetime import date

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import metric_query
from agent_app.semantic.executor import ROW_LIMIT, FakeRunner
from agent_app.semantic.layer import SemanticLayer, build_semantic_layer
from agent_app.semantic.models import Metric, Provenance
from agent_app.semantic.registry import MetricRegistry

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="s", request_id="r")


def _deps(runner=None, layer=None):
    settings = Settings(llm_api_key="sk-test", postgres_dsn="", mcp_config="")
    deps = build_deps(settings, model=object())
    if layer is None:
        layer = build_semantic_layer(
            settings,
            runner=runner or FakeRunner([{"month": "2026-11-01", "value": 7800}]),
        )
    return replace(deps, semantics=layer)


def _query(deps, metric_id: str, period: str = "last_month") -> dict:
    state = {
        "messages": [HumanMessage(content=metric_id)],
        "metric_id": metric_id,
        "semantic_period": period,
    }
    config: RunnableConfig = {"configurable": {"ctx": CTX}}
    return metric_query(state, config, deps=deps)


def test_fake_runner_returns_row(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_app.graph.semantic.resolve_period",
        lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
    )
    out = _query(_deps(), "revenue.signed")
    assert out["metric_result"]["rows"][0]["value"] == 7800
    for key in ("metric_id", "definition", "time_range", "provenance"):
        assert out["metric_result"].get(key)
    assert not out.get("metric_error")


def test_unknown_metric() -> None:
    out = _query(_deps(), "revenue.unknown")
    assert out["metric_error"] == "指标不存在或未认证。"


def test_draft_rejected() -> None:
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
    layer = SemanticLayer(MetricRegistry([draft]), FakeRunner())
    out = _query(_deps(layer=layer), "revenue.draft")
    assert out["metric_error"] == "指标不存在或未认证。"


def test_truncated_false_at_limit() -> None:
    rows = [{"month": "2026-11-01", "value": i} for i in range(ROW_LIMIT)]
    got, truncated = FakeRunner(rows).run("select 1", {})
    assert truncated is False
    assert len(got) == ROW_LIMIT


def test_truncated_true_over_limit() -> None:
    rows = [{"month": "2026-11-01", "value": i} for i in range(ROW_LIMIT + 1)]
    got, truncated = FakeRunner(rows).run("select 1", {})
    assert truncated is True
    assert len(got) == ROW_LIMIT
