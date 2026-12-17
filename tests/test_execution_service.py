"""ExecutionService：假 runner / 内存任务表，用 Event 同步线程。"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr

from agent_app.api.errors import AppError
from agent_app.api.execution import ExecutionService
from agent_app.api.schemas import task_to_view
from agent_app.api.security import Principal
from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.tasks.runner import TaskOutcome
from agent_app.tasks.store import FakeTaskStore, NullTaskStore

P = Principal(tenant_id="demo", store_id="store-1", operator_id="api")


class ScriptedRunner:
    def __init__(self, store, *, start_mode="complete", resume_mode="complete") -> None:
        self.store = store
        self.start_mode = start_mode
        self.resume_mode = resume_mode
        self.start_seen = threading.Event()
        self.start_hold = threading.Event()
        self.start_hold.set()
        self.start_done = threading.Event()
        self.resume_seen = threading.Event()
        self.resume_hold = threading.Event()
        self.resume_hold.set()
        self.resume_done = threading.Event()
        self.worker_ident: int | None = None
        self.cancel_calls = 0

    def start_task(self, ctx, task_id, question, recall=True, waiting_ttl_seconds=None):
        self.worker_ident = threading.get_ident()
        self.start_seen.set()
        self.start_hold.wait(timeout=5)
        try:
            if self.start_mode == "error":
                self.store.mark_failed(ctx, task_id, "secret-failure-xyz")
                raise RuntimeError("secret-failure-xyz")
            if self.start_mode == "waiting":
                payload = {
                    "type": "metric_choice",
                    "question": "检测到多个认证口径，请选择一个：",
                    "options": [{"id": "a", "name": "A"}],
                }
                expires = None
                if waiting_ttl_seconds:
                    expires = datetime.now(timezone.utc) + timedelta(
                        seconds=waiting_ttl_seconds
                    )
                self.store.mark_waiting(
                    ctx, task_id, payload, waiting_expires_at=expires
                )
                return TaskOutcome(task_id=task_id, status="waiting", text="", interrupt=payload)
            self.store.mark_completed(ctx, task_id, "ok-answer")
            return TaskOutcome(task_id=task_id, status="completed", text="ok-answer")
        finally:
            self.start_done.set()

    def resume_task(self, ctx, task_id, choice, waiting_ttl_seconds=None):
        self.worker_ident = threading.get_ident()
        self.resume_seen.set()
        self.resume_hold.wait(timeout=5)
        try:
            if self.resume_mode == "error":
                self.store.mark_failed(ctx, task_id, "secret-resume-xyz")
                raise RuntimeError("secret-resume-xyz")
            self.store.mark_completed(ctx, task_id, f"resumed:{choice}")
            return TaskOutcome(task_id=task_id, status="completed", text=f"resumed:{choice}")
        finally:
            self.resume_done.set()

    def cancel_atomic(self, ctx, task_id):
        self.cancel_calls += 1
        return self.store.mark_cancelled(ctx, task_id)

    def cancel(self, ctx, task_id):
        if self.cancel_atomic(ctx, task_id):
            return
        raise RuntimeError("只支持取消 waiting 任务")


def _svc(store=None, runner=None, max_concurrency=2, shutdown_timeout=2.0):
    store = store or FakeTaskStore()
    runner = runner or ScriptedRunner(store)
    return ExecutionService(
        runner,
        store,
        max_concurrency=max_concurrency,
        shutdown_timeout=shutdown_timeout,
        start_reaper=False,
    ), store, runner


def _chat(svc, rid, question, session):
    return svc.submit_chat(P, rid, question, session, f"k-{rid}")


def _resume(svc, rid, task_id, choice):
    return svc.submit_resume(P, rid, task_id, choice, f"k-{rid}")


def test_settings_api_bounds() -> None:
    with pytest.raises(ValueError, match="api_max_concurrency"):
        Settings(llm_api_key="sk-test", api_max_concurrency=0)
    with pytest.raises(ValueError, match="api_shutdown_timeout"):
        Settings(llm_api_key="sk-test", api_shutdown_timeout=0)
    Settings(llm_api_key=SecretStr("sk-test"), api_max_concurrency=1, api_shutdown_timeout=0.1)


def test_submit_chat_runs_on_worker_and_completes() -> None:
    svc, store, runner = _svc()
    runner.start_hold.clear()
    try:
        task = _chat(svc, "r1", "hello", "s-1")
        assert task.status == "running"
        assert task.session_id == "s-1"
        assert runner.start_seen.wait(timeout=2)
        assert runner.worker_ident != threading.get_ident()
        still = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert still is not None and still.status == "running"
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        done = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert done is not None
        assert done.status == "completed"
        assert done.answer == "ok-answer"
    finally:
        runner.start_hold.set()
        svc.close()


def test_waiting_blocks_same_session_chat() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    svc, _, _ = _svc(store=store, runner=runner)
    try:
        first = _chat(svc, "r1", "收入", "s-wait")
        assert runner.start_done.wait(timeout=2)
        waiting = store.get_by_task_id(first.task_id, P.tenant_id, P.store_id)
        assert waiting is not None and waiting.status == "waiting"
        with pytest.raises(AppError) as caught:
            _chat(svc, "r2", "另一问", "s-wait")
        assert caught.value.status_code == 409
        assert caught.value.code == "session_busy"
        assert caught.value.details["active_task_id"] == first.task_id
        assert caught.value.details["active_status"] == "waiting"
        assert len(store._rows) == 1
    finally:
        svc.close()


def test_running_blocks_same_session_other_session_ok() -> None:
    store = FakeTaskStore()
    runner_a = ScriptedRunner(store)
    runner_a.start_hold.clear()
    svc = ExecutionService(
        runner_a, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        first = _chat(svc, "r1", "a", "sess-a")
        assert runner_a.start_seen.wait(timeout=2)
        with pytest.raises(AppError) as caught:
            _chat(svc, "r2", "b", "sess-a")
        assert caught.value.status_code == 409
        assert caught.value.code == "session_busy"
        runner_b = ScriptedRunner(store)
        svc._runner = runner_b
        other = _chat(svc, "r3", "c", "sess-b")
        assert other.status in {"running", "completed"}
        assert other.session_id == "sess-b"
        assert runner_b.start_seen.wait(timeout=2)
        runner_b.start_hold.set()
        assert runner_b.start_done.wait(timeout=2)
        runner_a.start_hold.set()
        assert runner_a.start_done.wait(timeout=2)
        assert first.task_id != other.task_id
    finally:
        runner_a.start_hold.set()
        svc.close()


def test_global_concurrency_429_then_recovers() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        first = _chat(svc, "r1", "a", "s-1")
        assert runner.start_seen.wait(timeout=2)
        before = len(store._rows)
        with pytest.raises(AppError) as caught:
            _chat(svc, "r2", "b", "s-2")
        assert caught.value.status_code == 429
        assert caught.value.code == "too_many_requests"
        assert len(store._rows) == before
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        runner.start_seen.clear()
        runner.start_done.clear()
        runner.start_hold.clear()
        second = _chat(svc, "r3", "c", "s-2")
        assert second.status == "running"
        assert runner.start_seen.wait(timeout=2)
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        assert first.session_id != second.session_id
    finally:
        runner.start_hold.set()
        svc.close()


def test_resume_waiting_then_duplicate_and_non_waiting() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        created = _chat(svc, "r1", "收入", "s-r")
        assert runner.start_done.wait(timeout=2)
        runner.resume_hold.clear()
        resumed = _resume(svc, "r2", created.task_id, "1")
        assert resumed.status == "running"
        assert runner.resume_seen.wait(timeout=2)
        with pytest.raises(AppError) as busy:
            _resume(svc, "r3", created.task_id, "1")
        assert busy.value.status_code == 409
        runner.resume_hold.set()
        assert runner.resume_done.wait(timeout=2)
        done = store.get_by_task_id(created.task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
        assert done.answer == "resumed:1"
        with pytest.raises(AppError) as again:
            _resume(svc, "r4", created.task_id, "1")
        assert again.value.status_code == 409
        assert again.value.code == "invalid_task_state"
    finally:
        runner.resume_hold.set()
        svc.close()


def test_cancel_waiting_ok_running_conflict() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        running = _chat(svc, "r1", "q", "s-c")
        assert runner.start_seen.wait(timeout=2)
        with pytest.raises(AppError) as caught:
            svc.cancel(P, running.task_id)
        assert caught.value.status_code == 409
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)

        waiter = ScriptedRunner(store, start_mode="waiting")
        svc._runner = waiter
        waiting = _chat(svc, "r2", "q2", "s-c2")
        assert waiter.start_done.wait(timeout=2)
        cancelled = svc.cancel(P, waiting.task_id)
        assert cancelled.status == "cancelled"
        assert waiter.cancel_calls == 1
    finally:
        runner.start_hold.set()
        svc.close()


def test_background_error_marks_failed_without_leaking() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="error")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        task = _chat(svc, "r1", "boom", "s-err")
        assert runner.start_done.wait(timeout=2)
        failed = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert failed is not None and failed.status == "failed"
        view = task_to_view(failed)
        assert view.error == "任务执行失败"
        assert view.answer is None
        assert "secret-failure-xyz" not in (view.error or "")
        runner.start_mode = "complete"
        runner.start_seen.clear()
        runner.start_done.clear()
        nxt = _chat(svc, "r2", "ok", "s-err-2")
        assert runner.start_done.wait(timeout=2)
        later = store.get_by_task_id(nxt.task_id, P.tenant_id, P.store_id)
        assert later is not None
        assert later.status == "completed"
        assert later.answer == "ok-answer"
    finally:
        svc.close()


def test_close_rejects_and_waits_inflight() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        _chat(svc, "r1", "q", "s-close")
        assert runner.start_seen.wait(timeout=2)
        closed = threading.Event()

        def _close() -> None:
            svc.close()
            closed.set()

        thread = threading.Thread(target=_close)
        thread.start()
        assert not closed.wait(timeout=0.15)
        with pytest.raises(AppError) as caught:
            _chat(svc, "r2", "q2", "s-close-2")
        assert caught.value.status_code == 503
        assert caught.value.code == "service_unavailable"
        runner.start_hold.set()
        assert closed.wait(timeout=2)
        thread.join(timeout=2)
        svc.close()
    finally:
        runner.start_hold.set()
        svc.close()


def test_close_timeout_does_not_hang() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=0.05, start_reaper=False
    )
    try:
        _chat(svc, "r1", "q", "s-to")
        assert runner.start_seen.wait(timeout=2)
        svc.close()
    finally:
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        svc.close()


def test_get_task_isolates_tenant() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        task = _chat(svc, "r1", "q", "s-iso")
        assert runner.start_done.wait(timeout=2)
        other = Principal(tenant_id="other", store_id="store-1", operator_id="api")
        with pytest.raises(AppError) as caught:
            svc.get_task(other, task.task_id)
        assert caught.value.status_code == 404
        shop = Principal(tenant_id="demo", store_id="shop-9", operator_id="api")
        with pytest.raises(AppError) as missing:
            svc.get_task(shop, task.task_id)
        assert missing.value.status_code == 404
        found = svc.get_task(P, task.task_id)
        assert found.task_id == task.task_id
        with pytest.raises(AppError) as gone:
            svc.get_task(P, "no-such")
        assert gone.value.status_code == 404
    finally:
        svc.close()


def test_null_store_concurrent_and_get_by_task_id() -> None:
    store = NullTaskStore()
    ctx = RunContext(
        tenant_id="demo", store_id="store-1", session_id="s-mt", request_id="r"
    )
    other = RunContext(
        tenant_id="t2", store_id="store-1", session_id="s-mt", request_id="r"
    )
    errors: list[str] = []

    def worker(index: int) -> None:
        try:
            task_id = f"t{index:03d}"
            store.create(ctx, task_id, "q")
            row = store.get(ctx, task_id)
            assert row is not None
            store.mark_completed(ctx, task_id, "a")
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=2)
    assert errors == []
    assert len(store.list(ctx)) == 24
    store.create(other, "cross", "q")
    assert store.get_by_task_id("cross", "demo", "store-1") is None
    assert store.get_by_task_id("t000", "demo", "store-1") is not None
    assert store.get_by_task_id("t000", "t2", "store-1") is None
