"""任务租约、幂等、状态机：内存实现，注入时钟。"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr, ValidationError
from test_execution_service import ScriptedRunner, _chat

from agent_app.api.errors import AppError
from agent_app.api.execution import ExecutionService
from agent_app.api.schemas import encode_cursor, task_to_view
from agent_app.api.security import Principal
from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.tasks.store import FakeTaskStore

P = Principal(tenant_id="demo", store_id="store-1", operator_id="api")
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
CTX = RunContext("demo", "store-1", "s-1", "r")


def test_settings_task_timing_and_app_env() -> None:
    with pytest.raises(ValueError, match="task_lease_seconds"):
        Settings(llm_api_key="sk-test", task_lease_seconds=0)
    with pytest.raises(ValueError, match="task_heartbeat_seconds \\* 2"):
        Settings(llm_api_key="sk-test", task_lease_seconds=10, task_heartbeat_seconds=10)
    with pytest.raises(ValidationError):
        Settings(llm_api_key="sk-test", app_env="staging")  # type: ignore[arg-type]
    Settings(
        llm_api_key=SecretStr("sk-test"),
        app_env="dev",
        task_lease_seconds=2,
        task_heartbeat_seconds=1,
    )


def test_create_claim_renew_and_reaper() -> None:
    store = FakeTaskStore()
    store.create(CTX, "t1", "q", owner="api-1", lease_expires_at=NOW + timedelta(seconds=30))
    row = store.get(CTX, "t1")
    assert row is not None
    assert row.owner == "api-1"
    assert row.lease_expires_at == NOW + timedelta(seconds=30)
    assert store.renew_lease("t1", "other", NOW, NOW + timedelta(seconds=60)) is False
    assert store.renew_lease("t1", "api-1", NOW, NOW + timedelta(seconds=60)) is True
    renewed = store.get(CTX, "t1")
    assert renewed is not None
    assert renewed.lease_expires_at == NOW + timedelta(seconds=60)
    assert store.reap_expired_leases(NOW + timedelta(seconds=30)) == 0
    assert store.get(CTX, "t1").status == "running"
    assert store.reap_expired_leases(NOW + timedelta(seconds=61)) == 1
    failed = store.get(CTX, "t1")
    assert failed is not None
    assert failed.status == "failed"
    assert failed.owner == ""
    assert failed.lease_expires_at is None
    assert store.reap_expired_leases(NOW + timedelta(seconds=120)) == 0


def test_cli_task_without_lease_not_reaped() -> None:
    store = FakeTaskStore()
    store.create(CTX, "cli", "q")
    assert store.get(CTX, "cli").owner == ""
    assert store.reap_expired_leases(NOW + timedelta(days=1)) == 0
    assert store.get(CTX, "cli").status == "running"


def test_waiting_ttl_expires_and_unblocks_session() -> None:
    store = FakeTaskStore()
    store.create(CTX, "w1", "收入", owner="api-1", lease_expires_at=NOW + timedelta(seconds=30))
    assert store.mark_waiting(
        CTX, "w1", {"type": "metric_choice"}, waiting_expires_at=NOW + timedelta(seconds=10)
    )
    waiting = store.get(CTX, "w1")
    assert waiting is not None
    assert waiting.status == "waiting"
    assert waiting.owner == ""
    assert waiting.lease_expires_at is None
    view = task_to_view(waiting)
    assert view.waiting_expires_at == waiting.waiting_expires_at
    assert store.expire_waiting(NOW + timedelta(seconds=9)) == 0
    assert store.expire_waiting(NOW + timedelta(seconds=11)) == 1
    expired = store.get(CTX, "w1")
    assert expired is not None and expired.status == "expired"
    assert expired.waiting_expires_at is None
    assert task_to_view(expired).waiting_expires_at is None
    assert not store.claim_waiting(CTX, "w1")
    assert not store.mark_cancelled(CTX, "w1")
    counts = store.count_by_status("demo", "store-1")
    assert counts["expired"] == 1
    assert counts["waiting"] == 0
    assert counts["running"] == 0
    assert counts["completed"] == 0
    assert counts["cancelled"] == 0
    assert counts["failed"] == 0
    other = store.count_by_status("other", "store-1")
    assert other == {
        "running": 0,
        "waiting": 0,
        "completed": 0,
        "cancelled": 0,
        "failed": 0,
        "expired": 0,
    }


def test_late_worker_cannot_complete_failed_task() -> None:
    store = FakeTaskStore()
    store.create(CTX, "late", "q")
    store.mark_failed(CTX, "late", "lease expired")
    assert store.mark_completed(CTX, "late", "too-late") is False
    assert store.get(CTX, "late").status == "failed"
    assert store.mark_waiting(CTX, "late", {"x": 1}) is False


def test_idempotency_atomic_replay_conflict_and_ttl() -> None:
    store = FakeTaskStore()
    kind, task = store.accept_chat(
        CTX,
        operator_id="api",
        idem_key="k1",
        request_hash="h1",
        question="q",
        task_id="tid-1",
        owner="o",
        lease_expires_at=NOW + timedelta(seconds=30),
        idem_expires_at=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert kind == "created" and task is not None
    again, same = store.accept_chat(
        CTX,
        operator_id="api",
        idem_key="k1",
        request_hash="h1",
        question="q",
        task_id="tid-2",
        owner="o",
        lease_expires_at=NOW + timedelta(seconds=30),
        idem_expires_at=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert again == "replay"
    assert same is not None and same.task_id == "tid-1"
    conflict, _none = store.accept_chat(
        CTX,
        operator_id="api",
        idem_key="k1",
        request_hash="h2",
        question="other",
        task_id="tid-3",
        owner="o",
        lease_expires_at=NOW + timedelta(seconds=30),
        idem_expires_at=NOW + timedelta(seconds=60),
        now=NOW,
    )
    assert conflict == "conflict"
    assert store.cleanup_expired_idempotency(NOW + timedelta(seconds=59)) == 0
    assert store.cleanup_expired_idempotency(NOW + timedelta(seconds=61)) == 1
    reused, created = store.accept_chat(
        CTX,
        operator_id="api",
        idem_key="k1",
        request_hash="h2",
        question="other",
        task_id="tid-4",
        owner="o",
        lease_expires_at=NOW + timedelta(seconds=30),
        idem_expires_at=NOW + timedelta(hours=1),
        now=NOW + timedelta(seconds=61),
    )
    assert reused == "created"
    assert created is not None and created.task_id == "tid-4"


def test_idempotency_replay_skips_busy_and_concurrency(caplog) -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    svc = ExecutionService(
        runner, store, max_concurrency=1, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        first = svc.submit_chat(P, "r1", "hello", "s-busy", "same")
        assert runner.start_seen.wait(timeout=2)
        with caplog.at_level(logging.INFO, logger="agent_app.api"):
            replay = svc.submit_chat(P, "r2", "hello", "s-busy", "same")
        assert replay.task_id == first.task_id
        assert "event=task_replay" in caplog.text
        assert "request_id=r2" in caplog.text
        assert "request_id=-" not in caplog.text
        with pytest.raises(AppError) as caught:
            svc.submit_chat(P, "r3", "other", "s-other", "other-key")
        assert caught.value.status_code == 429
        runner.start_hold.set()
        assert runner.start_done.wait(timeout=2)
    finally:
        runner.start_hold.set()
        svc.close()


def test_concurrent_same_idempotency_key_one_task() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner, store, max_concurrency=8, shutdown_timeout=2.0, start_reaper=False
    )
    results: list = []
    errors: list = []

    def worker() -> None:
        try:
            results.append(svc.submit_chat(P, "r", "same-q", "s-c", "dup-key"))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        assert errors == []
        ids = {item.task_id for item in results}
        assert len(ids) == 1
        assert len(store._rows) == 1
        assert runner.start_done.wait(timeout=2)
    finally:
        svc.close()


def test_resume_idempotency_replay_after_complete() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    svc = ExecutionService(
        runner, store, max_concurrency=2, shutdown_timeout=2.0, start_reaper=False
    )
    try:
        created = _chat(svc, "r1", "收入", "s-r")
        assert runner.start_done.wait(timeout=2)
        first = svc.submit_resume(P, "r2", created.task_id, "1", "resume-k")
        assert runner.resume_done.wait(timeout=2)
        assert first.status in {"running", "completed"}
        replay = svc.submit_resume(P, "r3", created.task_id, "1", "resume-k")
        assert replay.task_id == created.task_id
        done = store.get_by_task_id(created.task_id, P.tenant_id, P.store_id)
        assert done is not None and done.status == "completed"
    finally:
        svc.close()


def test_list_page_stable_and_isolated() -> None:
    store = FakeTaskStore()
    ctx = RunContext("demo", "store-1", "s-page", "r")
    other = RunContext("other", "store-1", "s-page", "r")
    for i in range(3):
        store.create(ctx, f"t{i}", f"q{i}")
        store.mark_completed(ctx, f"t{i}", "a")
    store.create(other, "hidden", "q")
    page, nxt = store.list_page("demo", "store-1", "s-page", limit=2)
    assert len(page) == 2
    assert nxt is not None
    token = encode_cursor(nxt[0], nxt[1])
    assert token
    rest, end = store.list_page("demo", "store-1", "s-page", limit=2, cursor=nxt)
    assert len(rest) == 1
    assert end is None
    assert {item.task_id for item in page + rest} == {"t0", "t1", "t2"}
    empty, _ = store.list_page("other", "store-1", "nope", limit=20)
    assert empty == []


def test_reaper_thread_start_and_stop() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=1,
        shutdown_timeout=1.0,
        reaper_interval_seconds=60,
        start_reaper=True,
    )
    try:
        assert svc._reaper_thread is not None
        assert svc._reaper_thread.is_alive()
        store.create(
            CTX,
            "dead",
            "q",
            owner="old",
            lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        )
        leases, waiting, idem = svc.reap_once()
        assert leases == 1
        assert store.get(CTX, "dead").status == "failed"
        assert waiting == 0 and idem == 0
    finally:
        svc.close()
        assert svc._reaper_thread is None
