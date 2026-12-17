from dataclasses import replace
from datetime import date

import pytest
from langchain_core.messages import AIMessage, SystemMessage

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer
from agent_app.tasks.runner import TaskRunner, interrupt_payload

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="task-s", request_id="r")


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
        "memory_enabled": True,
        "checkpointer": "memory",
        "task_store": "none",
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


def _runner(deps=None):
    deps = deps or _deps()
    return TaskRunner(build_react(deps), deps), deps


def _pin_period(monkeypatch) -> None:
    monkeypatch.setattr(
        "agent_app.graph.semantic.resolve_period",
        lambda period, now=None: (date(2026, 11, 1), date(2026, 12, 1)),
    )


def test_settings_postgres_requires_task_store() -> None:
    with pytest.raises(ValueError, match="task_store=postgres"):
        Settings(llm_api_key="sk-test", checkpointer="postgres", task_store="none")
    with pytest.raises(ValueError, match="checkpointer=postgres"):
        Settings(llm_api_key="sk-test", checkpointer="memory", task_store="postgres")


def test_start_income_waiting() -> None:
    runner, deps = _runner()
    outcome = runner.start(CTX, "收入", recall=False)
    assert outcome.status == "waiting"
    task = deps.task_store.get(CTX, outcome.task_id)
    assert task is not None
    assert task.status == "waiting"
    options = interrupt_payload(outcome.interrupt)["options"]
    assert len(options) == 4
    listed = deps.task_store.list(CTX, ("waiting",))
    assert {item.task_id for item in listed} == {outcome.task_id}


def test_resume_index_completes(monkeypatch) -> None:
    _pin_period(monkeypatch)
    runner, deps = _runner()
    paused = runner.start(CTX, "上月收入怎么样", recall=False)
    first_id = interrupt_payload(paused.interrupt)["options"][0]["metric_id"]
    done = runner.resume(CTX, paused.task_id, "1")
    assert done.status == "completed"
    assert first_id in done.text
    assert "7,800" in done.text or "结果：7,800" in done.text
    task = deps.task_store.get(CTX, paused.task_id)
    assert task is not None
    assert task.status == "completed"


def test_resume_completed_rejected(monkeypatch) -> None:
    _pin_period(monkeypatch)
    runner, _deps = _runner()
    paused = runner.start(CTX, "上月收入怎么样", recall=False)
    runner.resume(CTX, paused.task_id, "签收收入")
    with pytest.raises(RuntimeError, match="不在等待状态"):
        runner.resume(CTX, paused.task_id, "1")


def test_cancel_waiting_and_reject_running() -> None:
    runner, deps = _runner()
    paused = runner.start(CTX, "收入", recall=False)
    runner.cancel(CTX, paused.task_id)
    task = deps.task_store.get(CTX, paused.task_id)
    assert task is not None
    assert task.status == "cancelled"
    deps.task_store.create(CTX, "running-1", "还在跑")
    deleted: list[str] = []
    runner._delete_thread = deleted.append  # type: ignore[method-assign]
    assert runner.cancel_atomic(CTX, "running-1") is False
    assert deleted == []
    with pytest.raises(RuntimeError, match="只支持取消"):
        runner.cancel(CTX, "running-1")
    with pytest.raises(RuntimeError, match="任务不存在"):
        runner.cancel(CTX, "missing-task")


def test_waiting_does_not_write_memory() -> None:
    runner, deps = _runner()
    before = len(deps.memory.history(CTX))
    runner.start(CTX, "收入", recall=False)
    assert len(deps.memory.history(CTX)) == before


def test_completed_writes_original_question(monkeypatch) -> None:
    _pin_period(monkeypatch)
    runner, deps = _runner()
    paused = runner.start(CTX, "上月收入怎么样", recall=False)
    runner.resume(CTX, paused.task_id, "签收收入")
    history = deps.memory.history(CTX)
    assert len(history) == 1
    assert history[0].human == "上月收入怎么样"
    assert "revenue.signed" in history[0].ai


def test_two_tasks_do_not_mix() -> None:
    runner, deps = _runner()
    a = runner.start(CTX, "收入", recall=False)
    b = runner.start(CTX, "营收", recall=False)
    assert a.task_id != b.task_id
    ids_a = {item["metric_id"] for item in interrupt_payload(a.interrupt)["options"]}
    ids_b = {item["metric_id"] for item in interrupt_payload(b.interrupt)["options"]}
    assert len(ids_a) == 4
    assert ids_b == {"revenue.signed", "revenue.confirmed"}
    runner.cancel(CTX, a.task_id)
    still_b = deps.task_store.get(CTX, b.task_id)
    assert still_b is not None
    assert still_b.status == "waiting"


def test_claim_waiting_is_single_use() -> None:
    runner, deps = _runner()
    paused = runner.start(CTX, "收入", recall=False)
    assert deps.task_store.claim_waiting(CTX, paused.task_id) is True
    assert deps.task_store.claim_waiting(CTX, paused.task_id) is False
    with pytest.raises(RuntimeError, match="不在等待状态"):
        runner.resume(CTX, paused.task_id, "1")
