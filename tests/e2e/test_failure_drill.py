"""五个真实进程故障场景。必须串行，且只用 E2E_POSTGRES_DSN。"""

from __future__ import annotations

import threading
import uuid

import pytest

from harness import utcnow

pytestmark = pytest.mark.e2e


def _uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _error_code(result) -> str:
    body = result.body if isinstance(result.body, dict) else {}
    err = body.get("error") if isinstance(body.get("error"), dict) else {}
    return str(err.get("code") or "")


def _assert_log_event(api, event: str, task_id: str, request_id: str) -> None:
    text = api.log_text()
    for line in text.splitlines():
        if (
            f"event={event}" in line
            and f"task_id={task_id}" in line
            and f"request_id={request_id}" in line
        ):
            return
    raise AssertionError(
        f"日志中没有同时带 task_id={task_id} request_id={request_id} 的 {event}"
    )


def test_b1_waiting_survives_restart(api, stub) -> None:
    session = _uid("s-b1")
    key = _uid("k-b1")
    created = api.chat("收入", session, key)
    assert created.status_code == 202
    task_id = created.body["task_id"]
    wait_rid = created.request_id
    waiting = api.wait_task(task_id, "waiting")
    assert waiting["interrupt"]
    api.restart()
    again = api.get_task(task_id)
    assert again.status_code == 200
    assert again.body["status"] == "waiting"
    resume_key = _uid("k-b1-resume")
    resumed = api.resume(task_id, "revenue.signed", resume_key)
    assert resumed.status_code == 202
    done = api.wait_task(task_id, "completed")
    assert done.get("answer")
    _assert_log_event(api, "task_waiting", task_id, wait_rid)
    _assert_log_event(api, "task_start", task_id, resumed.request_id)
    _assert_log_event(api, "task_completed", task_id, resumed.request_id)


def test_b2_kill_running_then_reap_failed(api, stub) -> None:
    session = _uid("s-b2")
    key = _uid("k-b2")
    stub.hold_next()
    created = api.chat("你好，E2E 强杀测试", session, key)
    assert created.status_code == 202
    task_id = created.body["task_id"]
    start_rid = created.request_id
    api.wait_task(task_id, "running", timeout=10)
    assert stub.wait_active(timeout=10)
    assert stub.request_count >= 1
    api.restart()
    failed = api.wait_task(task_id, "failed", timeout=20)
    assert failed["status"] == "failed"
    stub.release()
    retry = api.chat("你好，E2E 强杀测试-2", session, _uid("k-b2-retry"))
    assert retry.status_code == 202
    assert retry.body["task_id"] != task_id
    done = api.wait_task(retry.body["task_id"], "completed")
    assert done["status"] == "completed"
    old = api.get_task(task_id)
    assert old.body["status"] == "failed"
    listed = api.list_tasks(session)
    ids = [item["task_id"] for item in listed.body["items"]]
    assert task_id in ids
    assert retry.body["task_id"] in ids
    _assert_log_event(api, "task_start", task_id, start_rid)


def test_b3_idempotency_replays_across_restart(api, stub) -> None:
    session = _uid("s-b3")
    key = _uid("k-b3")
    question = "你好，E2E 幂等测试"
    first = api.chat(question, session, key)
    assert first.status_code == 202
    task_id = first.body["task_id"]
    first_rid = first.request_id
    api.wait_task(task_id, "completed")
    count_after = stub.request_count
    assert count_after >= 1
    api.restart()
    replay = api.chat(question, session, key)
    assert replay.status_code == 202
    assert replay.body["task_id"] == task_id
    assert replay.body["status"] == "completed"
    assert stub.request_count == count_after
    listed = api.list_tasks(session)
    ids = [item["task_id"] for item in listed.body["items"]]
    assert ids.count(task_id) == 1
    assert len(ids) == 1
    _assert_log_event(api, "task_completed", task_id, first_rid)
    _assert_log_event(api, "task_replay", task_id, replay.request_id)


def test_b4_postgres_connection_blip_recovers(api, stub) -> None:
    session = _uid("s-b4")
    key = _uid("k-b4")
    stub.hold_next()
    created = api.chat("你好，E2E 断连测试", session, key)
    assert created.status_code == 202
    task_id = created.body["task_id"]
    rid = created.request_id
    api.wait_task(task_id, "running", timeout=10)
    assert stub.wait_active(timeout=10)
    before = api.task_row(task_id)
    assert before is not None and before["status"] == "running"
    killed = api.terminate_other_backends()
    assert killed >= 1
    mid = None
    pause = threading.Event()
    elapsed = 0.0
    while elapsed < 5.0:
        mid = api.task_row(task_id)
        if (
            mid is not None
            and mid["status"] == "running"
            and mid["heartbeat_at"] is not None
            and before["heartbeat_at"] is not None
            and mid["heartbeat_at"] > before["heartbeat_at"]
        ):
            break
        pause.wait(0.25)
        elapsed += 0.25
    assert mid is not None
    assert mid["status"] == "running"
    assert mid["lease_expires_at"] is not None
    assert mid["lease_expires_at"] >= utcnow()
    assert mid["heartbeat_at"] is not None
    assert before["heartbeat_at"] is None or mid["heartbeat_at"] > before["heartbeat_at"]
    stub.release()
    done = api.wait_task(task_id, "completed", timeout=20)
    assert done["status"] == "completed"
    assert done.get("answer")
    _assert_log_event(api, "task_completed", task_id, rid)


def test_b5_concurrency_limit_then_recovers(api, stub) -> None:
    session_a = _uid("s-b5a")
    session_b = _uid("s-b5b")
    stub.hold_next()
    first = api.chat("你好，E2E 并发 A", session_a, _uid("k-b5a"))
    assert first.status_code == 202
    task_a = first.body["task_id"]
    api.wait_task(task_a, "running", timeout=10)
    assert stub.wait_active(timeout=10)
    busy = api.chat("你好，E2E 并发 B", session_b, _uid("k-b5b-1"))
    assert busy.status_code == 429
    assert _error_code(busy) == "too_many_requests"
    listed_b = api.list_tasks(session_b)
    assert listed_b.status_code == 200
    assert listed_b.body["items"] == []
    stub.release()
    api.wait_task(task_a, "completed")
    second = api.chat("你好，E2E 并发 B 再试", session_b, _uid("k-b5b-2"))
    assert second.status_code == 202
    task_b = second.body["task_id"]
    done_b = api.wait_task(task_b, "completed")
    assert done_b["status"] == "completed"
    _assert_log_event(api, "task_completed", task_a, first.request_id)
    _assert_log_event(api, "task_completed", task_b, second.request_id)
