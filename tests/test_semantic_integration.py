from datetime import date

import pytest
from langchain_core.messages import HumanMessage

from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import metric_query
from agent_app.semantic.executor import PgRunner
from agent_app.semantic.fixture import FIXTURE_STORE, FIXTURE_TENANT, NOVEMBER_TOTALS
from agent_app.semantic.layer import build_semantic_layer
from agent_app.semantic.seed import seed_fixture


@pytest.mark.integration
def test_november_fixture_totals() -> None:
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        import psycopg
    except ImportError:
        pytest.skip("未安装 psycopg")
    try:
        with psycopg.connect(settings.postgres_dsn, connect_timeout=3) as conn:
            seed_fixture(conn)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用（{exc}）")
    layer = build_semantic_layer(settings)
    if not isinstance(layer.runner, PgRunner):
        pytest.skip("PostgreSQL 不可用")
    start, end = date(2026, 11, 1), date(2026, 12, 1)
    for metric_id, expected in NOVEMBER_TOTALS.items():
        metric = layer.get(metric_id)
        assert metric is not None
        rows, truncated = layer.runner.run(
            metric.sql,
            {
                "tenant_id": FIXTURE_TENANT,
                "store_id": FIXTURE_STORE,
                "start": start,
                "end": end,
            },
        )
        assert truncated is False
        value = rows[0]["value"] if rows else 0
        assert abs(float(value) - expected) < 0.01, metric_id


@pytest.mark.integration
def test_metric_query_signed_november(monkeypatch) -> None:
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        import psycopg
    except ImportError:
        pytest.skip("未安装 psycopg")
    try:
        with psycopg.connect(settings.postgres_dsn, connect_timeout=3) as conn:
            seed_fixture(conn)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用（{exc}）")
    monkeypatch.setattr(
        "agent_app.graph.semantic.resolve_period",
        lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
    )
    deps = build_deps(settings.model_copy(update={"mcp_config": ""}), model=object())
    if not isinstance(deps.semantics.runner, PgRunner):
        pytest.skip("PostgreSQL 不可用")
    ctx = RunContext(
        tenant_id=FIXTURE_TENANT,
        store_id=FIXTURE_STORE,
        session_id="it",
        request_id="it",
    )
    out = metric_query(
        {
            "messages": [HumanMessage(content="签收收入")],
            "metric_id": "revenue.signed",
            "semantic_period": "last_month",
        },
        {"configurable": {"ctx": ctx}},
        deps=deps,
    )
    assert not out.get("metric_error")
    value = out["metric_result"]["rows"][0]["value"]
    assert abs(float(value) - 7800) < 0.01
