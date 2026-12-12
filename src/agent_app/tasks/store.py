"""任务表：PG 持久化；无库时进程内字典。

用途：记录 running/waiting/completed/cancelled/failed，claim_waiting 防重复 resume。
输入：RunContext + task_id。输出：Task 或状态变更。
"""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.memory.long_term import CONNECT_TIMEOUT
from agent_app.tasks.models import Task


class TaskStore(Protocol):
    """用途：任务状态接口。available=False 时调用方不应做跨进程恢复。"""

    available: bool
    reason: str

    def create(self, ctx: RunContext, task_id: str, question: str) -> None: ...

    def get(self, ctx: RunContext, task_id: str) -> Task | None: ...

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]: ...

    def mark_waiting(self, ctx: RunContext, task_id: str, payload: dict) -> None: ...

    def claim_waiting(self, ctx: RunContext, task_id: str) -> bool: ...

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> None: ...

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> None: ...

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> None: ...

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 的 running 任务标 failed。"""
        ...


class NullTaskStore:
    """用途：无 PG 时进程内字典。不跨进程；单测用 FakeTaskStore 别名。"""

    available = True
    reason = "memory"

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str, str], Task] = {}

    def create(self, ctx: RunContext, task_id: str, question: str) -> None:
        now = _now()
        self._rows[_key(ctx, task_id)] = Task(
            task_id=task_id,
            session_id=ctx.session_id,
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            thread_id=task_id,
            status="running",
            question=question,
            created_at=now,
            updated_at=now,
        )

    def get(self, ctx: RunContext, task_id: str) -> Task | None:
        return self._rows.get(_key(ctx, task_id))

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]:
        prefix = (ctx.tenant_id, ctx.store_id, ctx.session_id)
        items = [
            task
            for key, task in self._rows.items()
            if key[:3] == prefix and (statuses is None or task.status in statuses)
        ]
        items.sort(key=lambda item: item.created_at or datetime.min, reverse=True)
        return items

    def mark_waiting(self, ctx: RunContext, task_id: str, payload: dict) -> None:
        task = self.get(ctx, task_id)
        if task is None or task.status != "running":
            return
        self._rows[_key(ctx, task_id)] = _replace(
            task,
            status="waiting",
            interrupt_payload=copy.deepcopy(payload),
        )

    def claim_waiting(self, ctx: RunContext, task_id: str) -> bool:
        task = self.get(ctx, task_id)
        if task is None or task.status != "waiting":
            return False
        self._rows[_key(ctx, task_id)] = _replace(
            task, status="running", interrupt_payload=task.interrupt_payload
        )
        return True

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> None:
        task = self.get(ctx, task_id)
        if task is None:
            return
        now = _now()
        self._rows[_key(ctx, task_id)] = _replace(
            task,
            status="completed",
            answer=answer,
            interrupt_payload=None,
            completed_at=now,
        )

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> None:
        task = self.get(ctx, task_id)
        if task is None:
            return
        self._rows[_key(ctx, task_id)] = _replace(task, status="failed", error=error)

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> None:
        task = self.get(ctx, task_id)
        if task is None or task.status != "waiting":
            return
        self._rows[_key(ctx, task_id)] = _replace(
            task, status="cancelled", interrupt_payload=None
        )

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 的 running 任务标 failed。"""
        prefix = (ctx.tenant_id, ctx.store_id, ctx.session_id)
        changed = 0
        for key, task in list(self._rows.items()):
            if key[:3] != prefix:
                continue
            if task.status != "running":
                continue
            self._rows[key] = _replace(
                task,
                status="failed",
                error="worker lost",
            )
            changed += 1
        return changed


class FakeTaskStore(NullTaskStore):
    """用途：单测内存任务表。"""


class PgTaskStore:
    """用途：agent_task 落 PG。输入：POSTGRES_DSN / CHECKPOINT_DSN。"""

    available = True
    reason = ""

    def __init__(self, dsn: str) -> None:
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        probe = psycopg.connect(dsn, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT)
        probe.close()
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=4,
            timeout=CONNECT_TIMEOUT,
            reconnect_timeout=CONNECT_TIMEOUT,
            kwargs={"connect_timeout": CONNECT_TIMEOUT, "row_factory": dict_row},
            open=True,
        )
        self._ensure_schema()

    def _connect(self):
        return self._pool.connection()

    def _ensure_schema(self) -> None:
        folder = Path(__file__).with_name("migrations")
        script = (folder / "001_agent_task.sql").read_text(encoding="utf-8")
        with self._connect() as conn:
            for statement in script.split(";"):
                sql = statement.strip()
                if sql:
                    conn.execute(sql)
            conn.commit()

    def create(self, ctx: RunContext, task_id: str, question: str) -> None:
        sql = """
        INSERT INTO agent_task (
            task_id, session_id, tenant_id, store_id, thread_id, status, question
        )
        VALUES (%s, %s, %s, %s, %s, 'running', %s)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    task_id,
                    ctx.session_id,
                    ctx.tenant_id,
                    ctx.store_id,
                    task_id,
                    question,
                ),
            )
            conn.commit()

    def get(self, ctx: RunContext, task_id: str) -> Task | None:
        sql = """
        SELECT * FROM agent_task
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            ).fetchone()
        return _row_to_task(row) if row else None

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]:
        sql = """
        SELECT * FROM agent_task
        WHERE tenant_id = %s AND store_id = %s AND session_id = %s
        """
        params: list = [ctx.tenant_id, ctx.store_id, ctx.session_id]
        if statuses:
            sql += " AND status = ANY(%s)"
            params.append(list(statuses))
        sql += " ORDER BY created_at DESC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_task(row) for row in rows]

    def mark_waiting(self, ctx: RunContext, task_id: str, payload: dict) -> None:
        from psycopg.types.json import Jsonb

        sql = """
        UPDATE agent_task
        SET status = 'waiting', interrupt_payload = %s, updated_at = now()
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'running'
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    Jsonb(payload),
                    task_id,
                    ctx.tenant_id,
                    ctx.store_id,
                    ctx.session_id,
                ),
            )
            conn.commit()

    def claim_waiting(self, ctx: RunContext, task_id: str) -> bool:
        sql = """
        UPDATE agent_task
        SET status = 'running', updated_at = now()
        WHERE task_id = %s
          AND tenant_id = %s
          AND store_id = %s
          AND session_id = %s
          AND status = 'waiting'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            ).fetchone()
            conn.commit()
        return row is not None

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> None:
        sql = """
        UPDATE agent_task
        SET status = 'completed', answer = %s, interrupt_payload = NULL,
            completed_at = now(), updated_at = now(), error = NULL
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
        """
        with self._connect() as conn:
            conn.execute(
                sql, (answer, task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            )
            conn.commit()

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> None:
        sql = """
        UPDATE agent_task
        SET status = 'failed', error = %s, updated_at = now()
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
        """
        with self._connect() as conn:
            conn.execute(
                sql, (error, task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            )
            conn.commit()

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> None:
        sql = """
        UPDATE agent_task
        SET status = 'cancelled', updated_at = now()
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'waiting'
        """
        with self._connect() as conn:
            conn.execute(
                sql, (task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            )
            conn.commit()

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 的 running 任务标 failed。"""
        sql = """
        UPDATE agent_task
        SET status = 'failed', error = 'worker lost', updated_at = now()
        WHERE tenant_id = %s
          AND store_id = %s
          AND session_id = %s
          AND status = 'running'
        """
        with self._connect() as conn:
            result = conn.execute(
                sql,
                (ctx.tenant_id, ctx.store_id, ctx.session_id),
            )
            conn.commit()
            return result.rowcount if result.rowcount is not None else 0


def build_task_store(settings: Settings) -> TaskStore:
    """用途：按配置构造任务表。输入：Settings。输出：Pg 或内存实现。"""
    if settings.task_store != "postgres":
        return NullTaskStore()
    dsn = settings.checkpoint_dsn.strip() or settings.postgres_dsn.strip()
    if not dsn:
        raise RuntimeError("TASK_STORE=postgres 但未配置 CHECKPOINT_DSN / POSTGRES_DSN")
    return PgTaskStore(dsn)


def _key(ctx: RunContext, task_id: str) -> tuple[str, str, str, str]:
    return (ctx.tenant_id, ctx.store_id, ctx.session_id, task_id)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _replace(task: Task, **changes) -> Task:
    data = {
        "task_id": task.task_id,
        "session_id": task.session_id,
        "tenant_id": task.tenant_id,
        "store_id": task.store_id,
        "thread_id": task.thread_id,
        "status": task.status,
        "question": task.question,
        "answer": task.answer,
        "interrupt_payload": task.interrupt_payload,
        "error": task.error,
        "created_at": task.created_at,
        "updated_at": _now(),
        "completed_at": task.completed_at,
    }
    data.update(changes)
    return Task(**data)


def _row_to_task(row) -> Task:
    payload = row.get("interrupt_payload") if hasattr(row, "get") else row["interrupt_payload"]
    if payload is not None and not isinstance(payload, dict):
        payload = dict(payload)
    return Task(
        task_id=row["task_id"],
        session_id=row["session_id"],
        tenant_id=row["tenant_id"],
        store_id=row["store_id"],
        thread_id=row["thread_id"],
        status=row["status"],
        question=row["question"],
        answer=row["answer"] or "",
        interrupt_payload=payload,
        error=row["error"] or "",
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row.get("completed_at") if hasattr(row, "get") else row["completed_at"],
    )
