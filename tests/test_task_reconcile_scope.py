from agent_app.deps import RunContext
from agent_app.tasks.store import FakeTaskStore


def test_reconcile_only_current_session() -> None:
    store = FakeTaskStore()
    a = RunContext("t", "s", "session-a", "r1")
    b = RunContext("t", "s", "session-b", "r2")

    store.create(a, "task-a", "收入")
    store.create(b, "task-b", "收入")

    changed = store.reconcile_running(a)

    assert changed == 1
    assert store.get(a, "task-a").status == "failed"
    assert store.get(b, "task-b").status == "running"


def test_reconcile_does_not_touch_waiting() -> None:
    store = FakeTaskStore()
    a = RunContext("t", "s", "session-a", "r1")
    store.create(a, "task-a", "收入")
    store.mark_waiting(a, "task-a", {"options": []})
    store.reconcile_running(a)
    assert store.get(a, "task-a").status == "waiting"


def test_reconcile_does_not_touch_completed_or_cancelled() -> None:
    store = FakeTaskStore()
    a = RunContext("t", "s", "session-a", "r1")
    store.create(a, "done", "完成")
    store.mark_completed(a, "done", "ok")
    store.create(a, "wait", "取消")
    store.mark_waiting(a, "wait", {"options": []})
    store.mark_cancelled(a, "wait")
    assert store.reconcile_running(a) == 0
    assert store.get(a, "done").status == "completed"
    assert store.get(a, "wait").status == "cancelled"


def test_reconcile_scope_tenant_store() -> None:
    store = FakeTaskStore()
    a = RunContext("tenant-a", "store-1", "same-session", "r1")
    b = RunContext("tenant-b", "store-1", "same-session", "r2")
    c = RunContext("tenant-a", "store-2", "same-session", "r3")

    store.create(a, "task-a", "收入")
    store.create(b, "task-b", "收入")
    store.create(c, "task-c", "收入")

    changed = store.reconcile_running(a)

    assert changed == 1
    assert store.get(a, "task-a").status == "failed"
    assert store.get(b, "task-b").status == "running"
    assert store.get(c, "task-c").status == "running"


def test_reconcile_skips_leased_api_tasks() -> None:
    store = FakeTaskStore()
    a = RunContext("t", "s", "session-a", "r1")
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    store.create(a, "cli-task", "收入")
    store.create(
        a,
        "api-task",
        "收入",
        owner="host-1",
        lease_expires_at=now + timedelta(seconds=30),
    )
    changed = store.reconcile_running(a)
    assert changed == 1
    assert store.get(a, "cli-task").status == "failed"
    assert store.get(a, "api-task").status == "running"
