"""心跳 token、存储异常续租、非法 cursor。用 Event，不用 sleep 碰运气。"""

from __future__ import annotations

import base64
import json
import logging
import threading
from datetime import datetime, timezone

from agent_app.api.execution import ExecutionService
from agent_app.api.observability import ApiMetrics
from agent_app.api.schemas import decode_cursor, encode_cursor
from agent_app.api.security import Principal
from agent_app.deps import RunContext
from agent_app.tasks.store import FakeTaskStore
from test_execution_service import ScriptedRunner, _chat, _resume

P = Principal(tenant_id="demo", store_id="store-1", operator_id="api")


class CountingStore(FakeTaskStore):
    def __init__(self) -> None:
        super().__init__()
        self.renew_calls = 0
        self.renew_ok = threading.Event()
        self.missed = threading.Event()
        self.fail_left = 0
        self.renew_false = False
        self._lock_extra = threading.Lock()

    def renew_lease(self, task_id, owner, now, new_expires_at):
        with self._lock_extra:
            self.renew_calls += 1
            if self.fail_left > 0:
                self.fail_left -= 1
                raise RuntimeError("conn lost")
            if self.renew_false:
                self.missed.set()
                return False
        ok = super().renew_lease(task_id, owner, now, new_expires_at)
        if ok:
            self.renew_ok.set()
        return ok


class DeferredStopService(ExecutionService):
    """先放锁再停心跳，用来复现旧竞态；token 实现应仍安全。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.unlocked = threading.Event()
        self.allow_old_stop = threading.Event()

    def _finish_run(self, ctx, handle, status, elapsed, request_id) -> None:
        if status == "waiting":
            event = "task_waiting"
        elif status == "completed":
            event = "task_completed"
        else:
            event = "task_failed" if status == "failed" else "task_end"
        if self._metrics is not None:
            self._metrics.finish_execution(status, elapsed)
        self._release(ctx)
        self.unlocked.set()
        self.allow_old_stop.wait(timeout=5)
        self._stop_heartbeat(handle)


def test_stop_old_handle_does_not_kill_new() -> None:
    store = CountingStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=1,
        shutdown_timeout=2.0,
        heartbeat_seconds=0.05,
        lease_seconds=2,
        start_reaper=False,
    )
    try:
        store.create(
            RunContext("demo", "store-1", "s-hb", "r"),
            "same-task",
            "q",
            owner=svc.owner_id,
            lease_expires_at=datetime.now(timezone.utc),
        )
        old = svc._start_heartbeat("same-task")
        new = svc._start_heartbeat("same-task")
        assert old.token != new.token
        svc._stop_heartbeat(old)
        svc._stop_heartbeat(old)
        assert new.stop.is_set() is False
        assert new.thread.is_alive()
        assert store.renew_ok.wait(timeout=2)
        assert store.renew_calls >= 1
        with svc._hb_lock:
            assert old.token not in svc._heartbeats
            assert new.token in svc._heartbeats
    finally:
        svc.close()


def test_waiting_resume_does_not_stop_new_heartbeat() -> None:
    store = CountingStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    svc = DeferredStopService(
        runner,
        store,
        max_concurrency=2,
        shutdown_timeout=2.0,
        heartbeat_seconds=0.05,
        lease_seconds=2,
        start_reaper=False,
    )
    try:
        created = _chat(svc, "r1", "收入", "s-race")
        assert runner.start_done.wait(timeout=2)
        assert svc.unlocked.wait(timeout=2)
        with svc._hb_lock:
            old_tokens = {token for token in svc._heartbeats}
        assert old_tokens
        store.renew_ok.clear()
        runner.resume_hold.clear()
        resumed = _resume(svc, "r2", created.task_id, "1")
        assert runner.resume_seen.wait(timeout=2)
        with svc._hb_lock:
            new_handles = [
                handle
                for token, handle in svc._heartbeats.items()
                if token not in old_tokens
            ]
        assert len(new_handles) == 1
        new = new_handles[0]
        assert new.task_id == created.task_id
        svc.allow_old_stop.set()
        assert new.stop.is_set() is False
        assert new.thread.is_alive()
        assert store.renew_ok.wait(timeout=2)
        runner.resume_hold.set()
        assert runner.resume_done.wait(timeout=2)
        done = store.get_by_task_id(created.task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
        assert resumed.task_id == created.task_id
    finally:
        svc.allow_old_stop.set()
        runner.resume_hold.set()
        svc.close()


def test_heartbeat_survives_store_errors(caplog) -> None:
    store = CountingStore()
    store.fail_left = 2
    runner = ScriptedRunner(store)
    metrics = ApiMetrics()
    runner.start_hold.clear()
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=1,
        shutdown_timeout=2.0,
        heartbeat_seconds=0.05,
        lease_seconds=2,
        start_reaper=False,
        metrics=metrics,
    )
    try:
        with caplog.at_level(logging.WARNING, logger="agent_app.api"):
            task = _chat(svc, "r1", "q", "s-err")
            assert runner.start_seen.wait(timeout=2)
            assert store.renew_ok.wait(timeout=2)
        assert runner.worker_ident is not None
        with svc._hb_lock:
            handles = list(svc._heartbeats.values())
        assert len(handles) == 1
        assert handles[0].thread.is_alive()
        exported = metrics.export().decode("utf-8")
        assert "agent_task_heartbeat_errors_total" in exported
        assert "RuntimeError" in exported
        assert "conn lost" not in caplog.text
        assert "task_heartbeat_error" in caplog.text
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        done = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
    finally:
        runner.start_hold.set()
        svc.close()


def test_heartbeat_miss_exits_thread_task_still_runs() -> None:
    store = CountingStore()
    store.renew_false = True
    runner = ScriptedRunner(store)
    metrics = ApiMetrics()
    runner.start_hold.clear()
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=1,
        shutdown_timeout=2.0,
        heartbeat_seconds=0.05,
        lease_seconds=2,
        start_reaper=False,
        metrics=metrics,
    )
    try:
        task = _chat(svc, "r1", "q", "s-miss")
        assert runner.start_seen.wait(timeout=2)
        assert store.missed.wait(timeout=2)
        with svc._hb_lock:
            handles = list(svc._heartbeats.values())
        assert handles
        handles[0].thread.join(timeout=2)
        assert not handles[0].thread.is_alive()
        exported = metrics.export().decode("utf-8")
        assert "agent_task_heartbeat_miss_total" in exported
        still = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert still is not None and still.status == "running"
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
        done = store.get_by_task_id(task.task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
    finally:
        runner.start_hold.set()
        svc.close()


def test_decode_cursor_rejects_illegal_payloads() -> None:
    def _b64(payload) -> str:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")

    assert decode_cursor(_b64([])) is None
    assert decode_cursor("W10") is None
    assert decode_cursor(_b64("text")) is None
    assert decode_cursor(_b64(None)) is None
    assert decode_cursor(_b64(1)) is None
    assert decode_cursor(_b64({"id": "abc"})) is None
    assert decode_cursor(_b64({"t": "2026-12-17T00:00:00+00:00"})) is None
    assert decode_cursor(_b64({"t": 1, "id": "abc"})) is None
    assert decode_cursor(_b64({"t": "2026-12-17T00:00:00+00:00", "id": 1})) is None
    assert decode_cursor(_b64({"t": "2026-12-17T00:00:00+00:00", "id": ""})) is None
    assert decode_cursor(_b64({"t": "not-a-time", "id": "abc"})) is None
    ok = encode_cursor(datetime(2026, 12, 17, tzinfo=timezone.utc), "abc")
    decoded = decode_cursor(ok)
    assert decoded is not None
    assert decoded[1] == "abc"
