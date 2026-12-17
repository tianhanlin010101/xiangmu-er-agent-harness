"""取消竞态、并发幂等锁、执行/任务指标。用 Event，不用 sleep 碰运气。"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from test_api_tasks import AUTH, H, _client, _close
from test_execution_service import ScriptedRunner, _chat, _resume

from agent_app.api.errors import AppError
from agent_app.api.execution import ExecutionService
from agent_app.api.observability import ApiMetrics
from agent_app.api.security import Principal
from agent_app.tasks.models import TASK_STATUSES
from agent_app.tasks.store import FakeTaskStore

P = Principal(tenant_id="demo", store_id="store-1", operator_id="api")


class GateStore(FakeTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.accept_calls = 0
        self._gate = threading.Lock()

    def accept_chat(self, *args, **kwargs):
        with self._gate:
            self.accept_calls += 1
            first = self.accept_calls == 1
        if first:
            self.entered.set()
            self.release.wait(timeout=5)
        return super().accept_chat(*args, **kwargs)


class ReaperOnCancelStore(FakeTaskStore):
    def mark_cancelled(self, ctx, task_id):
        with self._lock:
            for key, task in list(self._rows.items()):
                if task.task_id != task_id:
                    continue
                if task.status == "waiting":
                    self._rows[key] = replace(
                        task,
                        status="expired",
                        owner="",
                        lease_expires_at=None,
                        heartbeat_at=None,
                        waiting_expires_at=None,
                    )
                    return False
        return super().mark_cancelled(ctx, task_id)


class FlakyCountStore(FakeTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.fail_count = False

    def count_by_status(self, tenant_id, store_id):
        if self.fail_count:
            raise RuntimeError("db down")
        return super().count_by_status(tenant_id, store_id)


class TrackingRunner(ScriptedRunner):
    def __init__(self, store, **kwargs) -> None:
        super().__init__(store, **kwargs)
        self.deleted: list[str] = []

    def cancel_atomic(self, ctx, task_id):
        self.cancel_calls += 1
        ok = self.store.mark_cancelled(ctx, task_id)
        if ok:
            self.deleted.append(task_id)
        return ok


def _wait_idle(svc, timeout: float = 2.0) -> None:
    with svc._futures_lock:
        pending = list(svc._futures)
    for future in pending:
        future.result(timeout=timeout)


def _metric_line(text: str, name: str, label: str | None = None) -> str | None:
    needle = name if label is None else f"{name}{{{label}"
    for line in text.splitlines():
        if line.startswith("#"):
            continue
        if label is None:
            if line.startswith(name + " "):
                return line
        elif needle in line:
            return line
    return None


def test_cancel_expired_is_409_not_500() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        task = _chat(svc, "r1", "收入", "s-exp")
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        store.expire_waiting(datetime.now(timezone.utc) + timedelta(hours=1))
        expired = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert expired is not None and expired.status == "expired"
        with pytest.raises(AppError) as caught:
            svc.cancel(P, task.task_id)
        assert caught.value.status_code == 409
        assert caught.value.code == "invalid_task_state"
    finally:
        svc.close()


def test_cancel_races_reaper_inside_mark_cancelled() -> None:
    store = ReaperOnCancelStore()
    runner = TrackingRunner(store, start_mode="waiting")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        task = _chat(svc, "r1", "收入", "s-race")
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        with pytest.raises(AppError) as caught:
            svc.cancel(P, task.task_id)
        assert caught.value.status_code == 409
        assert caught.value.code == "invalid_task_state"
        row = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert row is not None and row.status == "expired"
        assert runner.deleted == []
    finally:
        svc.close()


def test_cancel_waiting_deletes_checkpoint_missing_is_404() -> None:
    store = FakeTaskStore()
    runner = TrackingRunner(store, start_mode="waiting")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        task = _chat(svc, "r1", "收入", "s-ok")
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        cancelled = svc.cancel(P, task.task_id)
        assert cancelled.status == "cancelled"
        assert runner.deleted == [task.task_id]
        with pytest.raises(AppError) as missing:
            svc.cancel(P, "no-such")
        assert missing.value.status_code == 404
        assert missing.value.code == "not_found"
    finally:
        svc.close()


def test_concurrent_same_idempotency_key_replays() -> None:
    store = GateStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    results: list = []
    errors: list = []

    def worker(rid: str) -> None:
        try:
            results.append(svc.submit_chat(P, rid, "hello", "s-idem", "same-key"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    try:
        first = threading.Thread(target=worker, args=("r1",))
        first.start()
        assert store.entered.wait(timeout=2)
        second = threading.Thread(target=worker, args=("r2",))
        second.start()
        assert second.is_alive()
        assert store.accept_calls == 1
        store.release.set()
        first.join(timeout=2)
        second.join(timeout=2)
        assert errors == []
        assert len(results) == 2
        assert results[0].task_id == results[1].task_id
        assert len(store._rows) == 1
        assert store.accept_calls == 1
        assert runner.start_done.wait(timeout=2)
        done = store.get_by_task_id(results[0].task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
    finally:
        store.release.set()
        svc.close()


def test_concurrent_same_key_different_payload_conflicts() -> None:
    store = GateStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    results: list = []
    errors: list[AppError] = []

    def worker(rid: str, question: str) -> None:
        try:
            results.append(svc.submit_chat(P, rid, question, "s-cf", "same-key"))
        except AppError as exc:
            errors.append(exc)

    try:
        first = threading.Thread(target=worker, args=("r1", "hello"))
        first.start()
        assert store.entered.wait(timeout=2)
        second = threading.Thread(target=worker, args=("r2", "other"))
        second.start()
        store.release.set()
        first.join(timeout=2)
        second.join(timeout=2)
        assert len(results) == 1
        assert len(errors) == 1
        assert errors[0].status_code == 409
        assert errors[0].code == "idempotency_conflict"
        assert len(store._rows) == 1
    finally:
        store.release.set()
        svc.close()


def test_rejected_request_releases_idem_lock() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        occupied = svc.submit_chat(P, "r1", "a", "s-1", "other-key")
        assert runner.start_seen.wait(timeout=2)
        with pytest.raises(AppError) as caught:
            svc.submit_chat(P, "r2", "q", "s-2", "retry-key")
        assert caught.value.status_code == 429
        assert store.get_idempotency(
            P.tenant_id,
            P.store_id,
            P.operator_id,
            "chat",
            "retry-key",
            datetime.now(timezone.utc),
        ) is None
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        runner.start_seen.clear()
        runner.start_done.clear()
        retry = svc.submit_chat(P, "r3", "q", "s-2", "retry-key")
        assert runner.start_done.wait(timeout=2)
        assert retry.task_id != occupied.task_id
        assert retry.session_id == "s-2"
    finally:
        runner.start_hold.set()
        svc.close()


def test_waiting_metrics_are_execution_not_completed() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    metrics = ApiMetrics()
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=2,
        shutdown_timeout=2.0,
        start_reaper=False,
        metrics=metrics,
    )
    try:
        task = _chat(svc, "r1", "收入", "s-m")
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        exported = metrics.export().decode("utf-8")
        assert 'agent_task_executions_total{outcome="waiting"}' in exported
        assert "agent_tasks_finished_total" not in exported
        metrics.set_task_counts(svc.task_status_counts(P))
        exported = metrics.export().decode("utf-8")
        waiting = _metric_line(exported, "agent_tasks_by_status", 'status="waiting"')
        completed = _metric_line(exported, "agent_tasks_by_status", 'status="completed"')
        assert waiting is not None and waiting.endswith(" 1.0")
        assert completed is not None and completed.endswith(" 0.0")
        inflight = _metric_line(exported, "agent_task_executions_in_flight")
        assert inflight is not None and inflight.endswith(" 0.0")

        runner.resume_hold.clear()
        _resume(svc, "r2", task.task_id, "1")
        assert runner.resume_seen.wait(timeout=2)
        mid = metrics.export().decode("utf-8")
        running = _metric_line(mid, "agent_task_executions_in_flight")
        assert running is not None and running.endswith(" 1.0")
        runner.resume_hold.set()
        assert runner.resume_done.wait(timeout=2)
        _wait_idle(svc)
        metrics.set_task_counts(svc.task_status_counts(P))
        done = metrics.export().decode("utf-8")
        assert 'agent_task_executions_total{outcome="waiting"}' in done
        assert 'agent_task_executions_total{outcome="completed"}' in done
        waiting = _metric_line(done, "agent_tasks_by_status", 'status="waiting"')
        completed = _metric_line(done, "agent_tasks_by_status", 'status="completed"')
        assert waiting is not None and waiting.endswith(" 0.0")
        assert completed is not None and completed.endswith(" 1.0")
        inflight = _metric_line(done, "agent_task_executions_in_flight")
        assert inflight is not None and inflight.endswith(" 0.0")
    finally:
        runner.resume_hold.set()
        svc.close()


def test_inflight_gauge_not_negative_on_fast_complete() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    metrics = ApiMetrics()
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=1,
        shutdown_timeout=2.0,
        start_reaper=False,
        metrics=metrics,
    )
    try:
        _chat(svc, "r1", "q", "s-fast")
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        text = metrics.export().decode("utf-8")
        inflight = _metric_line(text, "agent_task_executions_in_flight")
        assert inflight is not None
        value = float(inflight.rsplit(" ", 1)[-1])
        assert value == 0.0
        assert 'outcome="completed"' in text
    finally:
        svc.close()


def test_metrics_count_failure_does_not_500() -> None:
    store = FlakyCountStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        created = client.post(
            "/v1/chat",
            json={"question": "收入", "session_id": "s-mc"},
            headers=H("k-mc"),
        )
        assert created.status_code == 202
        assert runner.start_done.wait(timeout=2)
        _wait_idle(svc)
        ok = client.get("/metrics", headers=AUTH)
        assert ok.status_code == 200
        assert 'agent_tasks_by_status{status="waiting"} 1.0' in ok.text
        store.fail_count = True
        failed = client.get("/metrics", headers=AUTH)
        assert failed.status_code == 200
        assert 'agent_tasks_by_status{status="waiting"} 1.0' not in failed.text
        assert "agent_http_requests_total" in failed.text
        assert "agent_tasks_finished_total" not in failed.text
    finally:
        _close(client, svc)


def test_count_by_status_fills_zeros() -> None:
    store = FakeTaskStore()
    counts = store.count_by_status("demo", "store-1")
    assert set(counts) == set(TASK_STATUSES)
    assert all(value == 0 for value in counts.values())
