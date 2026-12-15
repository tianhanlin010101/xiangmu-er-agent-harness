import uuid
from dataclasses import replace
from datetime import date

import pytest
from langchain_core.messages import AIMessage, SystemMessage

from agent_app.checkpoint.runtime import build_checkpointer
from agent_app.config import Settings, load_settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer
from agent_app.tasks.runner import TaskRunner, interrupt_payload
from agent_app.tasks.store import PgTaskStore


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


def _pg_settings() -> Settings:
    loaded = load_settings()
    dsn = loaded.postgres_dsn.strip()
    if not dsn:
        pytest.skip("未配置 POSTGRES_DSN")
    return Settings(
        llm_api_key="sk-test",
        postgres_dsn=dsn,
        checkpoint_dsn=dsn,
        checkpoint_schema="langgraph",
        checkpointer="postgres",
        task_store="postgres",
        memory_enabled=False,
        interrupt_enabled=True,
        mcp_config="",
    )


def _open_pg():
    settings = _pg_settings()
    try:
        store = PgTaskStore(settings.postgres_dsn)
        runtime = build_checkpointer(settings)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用（{exc}）")
    return settings, store, runtime


def _ctx() -> RunContext:
    return RunContext(
        tenant_id="task-pg",
        store_id="store-1",
        session_id=f"s-{uuid.uuid4().hex}",
        request_id="r",
    )


def _deps(settings, checkpointer, store):
    base = settings.model_copy(update={"checkpointer": "memory", "task_store": "none"})
    deps = build_deps(base, model=FakeModel())
    layer = build_semantic_layer(
        settings, runner=FakeRunner([{"month": "2026-11-01", "value": 7800}])
    )
    return replace(
        deps,
        settings=settings,
        semantics=layer,
        checkpointer=checkpointer,
        task_store=store,
    )


def _pin_period(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_app.graph.semantic.resolve_period",
        lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
    )


@pytest.mark.integration
def test_postgres_saver_setup_creates_schema() -> None:
    settings, _store, runtime = _open_pg()
    try:
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(settings.postgres_dsn, row_factory=dict_row) as conn:
            rows = conn.execute(
                """
                SELECT tablename FROM pg_tables
                WHERE schemaname = %s AND tablename = 'checkpoints'
                """,
                (settings.checkpoint_schema,),
            ).fetchall()
        assert rows
    finally:
        runtime.close()


@pytest.mark.integration
def test_start_waiting_survives_new_graph(monkeypatch) -> None:
    _pin_period(monkeypatch)
    settings, store, first = _open_pg()
    second = None
    ctx = _ctx()
    try:
        deps1 = _deps(settings, first, store)
        paused = TaskRunner(build_react(deps1), deps1).start(ctx, "收入", recall=False)
        assert paused.status == "waiting"
        checkpoint = first.saver.get_tuple({"configurable": {"thread_id": paused.task_id}})
        assert checkpoint is not None
        first.close()
        first = None

        second = build_checkpointer(settings)
        deps2 = _deps(settings, second, store)
        listed = store.list(ctx, ("waiting",))
        assert {item.task_id for item in listed} == {paused.task_id}
        done = TaskRunner(build_react(deps2), deps2).resume(ctx, paused.task_id, "1")
        assert done.status == "completed"
        first_id = interrupt_payload(paused.interrupt)["options"][0]["metric_id"]
        assert first_id in done.text
        gone = second.saver.get_tuple({"configurable": {"thread_id": paused.task_id}})
        assert gone is None
        with pytest.raises(RuntimeError, match="不在等待状态"):
            TaskRunner(build_react(deps2), deps2).resume(ctx, paused.task_id, "1")
    finally:
        if first is not None:
            first.close()
        if second is not None:
            second.close()


@pytest.mark.integration
def test_claim_waiting_and_reconcile_and_cancel() -> None:
    settings, store, runtime = _open_pg()
    ctx = _ctx()
    try:
        deps = _deps(settings, runtime, store)
        runner = TaskRunner(build_react(deps), deps)
        paused = runner.start(ctx, "收入", recall=False)
        assert store.claim_waiting(ctx, paused.task_id) is True
        assert store.claim_waiting(ctx, paused.task_id) is False

        running_id = uuid.uuid4().hex
        store.create(ctx, running_id, "还在跑")
        assert store.reconcile_running(ctx) >= 1
        failed = store.get(ctx, running_id)
        assert failed is not None
        assert failed.status == "failed"
        assert failed.error == "worker lost"

        again = runner.start(ctx, "收入", recall=False)
        runner.cancel(ctx, again.task_id)
        cancelled = store.get(ctx, again.task_id)
        assert cancelled is not None
        assert cancelled.status == "cancelled"
        assert runtime.saver.get_tuple({"configurable": {"thread_id": again.task_id}}) is None
    finally:
        runtime.close()


@pytest.mark.integration
def test_pg_reconcile_scope() -> None:
    _settings, store, runtime = _open_pg()
    suffix = uuid.uuid4().hex
    a = RunContext("task-pg", "store-1", f"session-a-{suffix}", "r1")
    b = RunContext("task-pg", "store-1", f"session-b-{suffix}", "r2")
    other_tenant = RunContext("task-pg-other", "store-1", f"session-a-{suffix}", "r3")
    task_a = f"a-{suffix}"
    task_b = f"b-{suffix}"
    task_c = f"c-{suffix}"
    try:
        store.create(a, task_a, "收入")
        store.create(b, task_b, "收入")
        store.create(other_tenant, task_c, "收入")
        store.create(a, f"wait-{suffix}", "候选")
        store.mark_waiting(a, f"wait-{suffix}", {"options": []})

        changed = store.reconcile_running(a)

        assert changed == 1
        assert store.get(a, task_a).status == "failed"
        assert store.get(b, task_b).status == "running"
        assert store.get(other_tenant, task_c).status == "running"
        assert store.get(a, f"wait-{suffix}").status == "waiting"
    finally:
        runtime.close()
