"""任务表：PG 持久化；无库时进程内字典。

用途：记录 running/waiting/completed/cancelled/failed/expired；API 任务带租约与幂等。
输入：RunContext + task_id。输出：Task 或状态变更。
"""

from __future__ import annotations

import copy
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Protocol

from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.memory.long_term import CONNECT_TIMEOUT
from agent_app.tasks.models import TASK_STATUSES, IdempotencyRecord, Task

AcceptKind = Literal["created", "replay", "conflict", "rejected"]


class TaskStore(Protocol):
    """用途：任务状态接口。available=False 时调用方不应做跨进程恢复。"""

    available: bool
    reason: str

    def create(
        self,
        ctx: RunContext,
        task_id: str,
        question: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> None: ...

    def get(self, ctx: RunContext, task_id: str) -> Task | None: ...

    def get_by_task_id(self, task_id: str, tenant_id: str, store_id: str) -> Task | None: ...

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]: ...

    def list_page(
        self,
        tenant_id: str,
        store_id: str,
        session_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 20,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[list[Task], tuple[datetime, str] | None]: ...

    def mark_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        payload: dict,
        *,
        waiting_expires_at: datetime | None = None,
    ) -> bool: ...

    def claim_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> bool: ...

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> bool: ...

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> bool: ...

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> bool: ...

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 且无租约的 CLI running 任务标 failed。"""
        ...

    def renew_lease(
        self, task_id: str, owner: str, now: datetime, new_expires_at: datetime
    ) -> bool: ...

    def reap_expired_leases(self, now: datetime) -> int: ...

    def expire_waiting(self, now: datetime) -> int: ...

    def cleanup_expired_idempotency(self, now: datetime) -> int: ...

    def count_by_status(self, tenant_id: str, store_id: str) -> dict[str, int]: ...

    def ping(self) -> bool: ...

    def get_idempotency(
        self,
        tenant_id: str,
        store_id: str,
        operator_id: str,
        endpoint: str,
        idem_key: str,
        now: datetime,
    ) -> IdempotencyRecord | None: ...

    def accept_chat(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        question: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]: ...

    def accept_resume(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]: ...


class NullTaskStore:
    """用途：无 PG 时进程内字典。不跨进程；单测用 FakeTaskStore 别名。"""

    available = True
    reason = "memory"

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str, str, str], Task] = {}
        self._idem: dict[tuple[str, str, str, str, str], IdempotencyRecord] = {}
        self._lock = threading.RLock()

    def create(
        self,
        ctx: RunContext,
        task_id: str,
        question: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> None:
        now = _now()
        with self._lock:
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
                owner=owner or "",
                lease_expires_at=lease_expires_at,
                heartbeat_at=now if owner else None,
            )

    def get(self, ctx: RunContext, task_id: str) -> Task | None:
        with self._lock:
            return self._rows.get(_key(ctx, task_id))

    def get_by_task_id(self, task_id: str, tenant_id: str, store_id: str) -> Task | None:
        with self._lock:
            for (tenant, store, _session, tid), task in self._rows.items():
                if tid == task_id and tenant == tenant_id and store == store_id:
                    return task
            return None

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]:
        prefix = (ctx.tenant_id, ctx.store_id, ctx.session_id)
        with self._lock:
            items = [
                task
                for key, task in self._rows.items()
                if key[:3] == prefix and (statuses is None or task.status in statuses)
            ]
        items.sort(key=_page_key, reverse=True)
        return items

    def list_page(
        self,
        tenant_id: str,
        store_id: str,
        session_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 20,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[list[Task], tuple[datetime, str] | None]:
        prefix = (tenant_id, store_id, session_id)
        with self._lock:
            items = [
                task
                for key, task in self._rows.items()
                if key[:3] == prefix and (statuses is None or task.status in statuses)
            ]
        items.sort(key=_page_key, reverse=True)
        if cursor is not None:
            items = [task for task in items if _page_key(task) < cursor]
        page = items[: limit + 1]
        extra = len(page) > limit
        page = page[:limit]
        nxt = _page_key(page[-1]) if extra and page else None
        return page, nxt

    def mark_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        payload: dict,
        *,
        waiting_expires_at: datetime | None = None,
    ) -> bool:
        with self._lock:
            task = self._rows.get(_key(ctx, task_id))
            if task is None or task.status != "running":
                return False
            self._rows[_key(ctx, task_id)] = _replace(
                task,
                status="waiting",
                interrupt_payload=copy.deepcopy(payload),
                owner="",
                lease_expires_at=None,
                heartbeat_at=None,
                waiting_expires_at=waiting_expires_at,
            )
            return True

    def claim_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> bool:
        with self._lock:
            task = self._rows.get(_key(ctx, task_id))
            if task is None or task.status != "waiting":
                return False
            now = _now()
            self._rows[_key(ctx, task_id)] = _replace(
                task,
                status="running",
                interrupt_payload=task.interrupt_payload,
                owner=owner or "",
                lease_expires_at=lease_expires_at,
                heartbeat_at=now if owner else None,
                waiting_expires_at=None,
            )
            return True

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> bool:
        with self._lock:
            task = self._rows.get(_key(ctx, task_id))
            if task is None or task.status != "running":
                return False
            now = _now()
            self._rows[_key(ctx, task_id)] = _replace(
                task,
                status="completed",
                answer=answer,
                interrupt_payload=None,
                completed_at=now,
                **_clear_lease(),
            )
            return True

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> bool:
        with self._lock:
            task = self._rows.get(_key(ctx, task_id))
            if task is None or task.status != "running":
                return False
            self._rows[_key(ctx, task_id)] = _replace(
                task, status="failed", error=error, **_clear_lease()
            )
            return True

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> bool:
        with self._lock:
            task = self._rows.get(_key(ctx, task_id))
            if task is None or task.status != "waiting":
                return False
            self._rows[_key(ctx, task_id)] = _replace(
                task,
                status="cancelled",
                interrupt_payload=None,
                **_clear_lease(),
            )
            return True

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 且无租约的 CLI running 任务标 failed。"""
        prefix = (ctx.tenant_id, ctx.store_id, ctx.session_id)
        changed = 0
        with self._lock:
            for key, task in list(self._rows.items()):
                if key[:3] != prefix:
                    continue
                if task.status != "running":
                    continue
                if task.owner or task.lease_expires_at is not None:
                    continue
                self._rows[key] = _replace(
                    task,
                    status="failed",
                    error="worker lost",
                    **_clear_lease(),
                )
                changed += 1
        return changed

    def renew_lease(
        self, task_id: str, owner: str, now: datetime, new_expires_at: datetime
    ) -> bool:
        with self._lock:
            for key, task in list(self._rows.items()):
                if task.task_id != task_id:
                    continue
                if task.status != "running" or task.owner != owner:
                    return False
                self._rows[key] = _replace(
                    task,
                    lease_expires_at=new_expires_at,
                    heartbeat_at=now,
                )
                return True
            return False

    def reap_expired_leases(self, now: datetime) -> int:
        changed = 0
        with self._lock:
            for key, task in list(self._rows.items()):
                if task.status != "running":
                    continue
                if task.lease_expires_at is None or task.lease_expires_at >= now:
                    continue
                self._rows[key] = _replace(
                    task,
                    status="failed",
                    error="lease expired",
                    **_clear_lease(),
                )
                changed += 1
        return changed

    def expire_waiting(self, now: datetime) -> int:
        changed = 0
        with self._lock:
            for key, task in list(self._rows.items()):
                if task.status != "waiting":
                    continue
                if task.waiting_expires_at is None or task.waiting_expires_at >= now:
                    continue
                self._rows[key] = _replace(
                    task,
                    status="expired",
                    interrupt_payload=task.interrupt_payload,
                    **_clear_lease(),
                )
                changed += 1
        return changed

    def cleanup_expired_idempotency(self, now: datetime) -> int:
        with self._lock:
            stale = [key for key, rec in self._idem.items() if rec.expires_at <= now]
            for key in stale:
                del self._idem[key]
        return len(stale)

    def count_by_status(self, tenant_id: str, store_id: str) -> dict[str, int]:
        counts = {status: 0 for status in TASK_STATUSES}
        with self._lock:
            for (tenant, store, _session, _tid), task in self._rows.items():
                if tenant != tenant_id or store != store_id:
                    continue
                if task.status in counts:
                    counts[task.status] += 1
        return counts

    def ping(self) -> bool:
        return True

    def get_idempotency(
        self,
        tenant_id: str,
        store_id: str,
        operator_id: str,
        endpoint: str,
        idem_key: str,
        now: datetime,
    ) -> IdempotencyRecord | None:
        key = (tenant_id, store_id, operator_id, endpoint, idem_key)
        with self._lock:
            rec = self._idem.get(key)
            if rec is None or rec.expires_at <= now:
                return None
            return rec

    def accept_chat(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        question: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]:
        key = (ctx.tenant_id, ctx.store_id, operator_id, "chat", idem_key)
        with self._lock:
            rec = self._idem.get(key)
            if rec is not None and rec.expires_at > now:
                if rec.request_hash != request_hash:
                    return "conflict", None
                return "replay", self.get_by_task_id(rec.task_id, ctx.tenant_id, ctx.store_id)
            if rec is not None:
                del self._idem[key]
            self.create(
                ctx,
                task_id,
                question,
                owner=owner,
                lease_expires_at=lease_expires_at,
            )
            self._idem[key] = IdempotencyRecord(
                tenant_id=ctx.tenant_id,
                store_id=ctx.store_id,
                operator_id=operator_id,
                endpoint="chat",
                idem_key=idem_key,
                request_hash=request_hash,
                task_id=task_id,
                created_at=now,
                expires_at=idem_expires_at,
            )
            return "created", self.get(ctx, task_id)

    def accept_resume(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]:
        key = (ctx.tenant_id, ctx.store_id, operator_id, "resume", idem_key)
        with self._lock:
            rec = self._idem.get(key)
            if rec is not None and rec.expires_at > now:
                if rec.request_hash != request_hash:
                    return "conflict", None
                return "replay", self.get_by_task_id(rec.task_id, ctx.tenant_id, ctx.store_id)
            if rec is not None:
                del self._idem[key]
            if not self.claim_waiting(
                ctx, task_id, owner=owner, lease_expires_at=lease_expires_at
            ):
                return "rejected", None
            self._idem[key] = IdempotencyRecord(
                tenant_id=ctx.tenant_id,
                store_id=ctx.store_id,
                operator_id=operator_id,
                endpoint="resume",
                idem_key=idem_key,
                request_hash=request_hash,
                task_id=task_id,
                created_at=now,
                expires_at=idem_expires_at,
            )
            return "created", self.get(ctx, task_id)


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
            check=ConnectionPool.check_connection,
            open=True,
        )
        self._ensure_schema()

    def _connect(self):
        return self._pool.connection()

    def _ensure_schema(self) -> None:
        folder = Path(__file__).with_name("migrations")
        scripts = sorted(folder.glob("*.sql"))
        with self._connect() as conn:
            for path in scripts:
                script = path.read_text(encoding="utf-8")
                for statement in script.split(";"):
                    sql = statement.strip()
                    if sql:
                        conn.execute(sql)
            conn.commit()

    def create(
        self,
        ctx: RunContext,
        task_id: str,
        question: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> None:
        sql = """
        INSERT INTO agent_task (
            task_id, session_id, tenant_id, store_id, thread_id, status, question,
            owner, lease_expires_at, heartbeat_at
        )
        VALUES (%s, %s, %s, %s, %s, 'running', %s, %s, %s, %s)
        """
        heartbeat = _now() if owner else None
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
                    owner or "",
                    lease_expires_at,
                    heartbeat,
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

    def get_by_task_id(self, task_id: str, tenant_id: str, store_id: str) -> Task | None:
        sql = """
        SELECT * FROM agent_task
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s
        """
        with self._connect() as conn:
            row = conn.execute(sql, (task_id, tenant_id, store_id)).fetchone()
        return _row_to_task(row) if row else None

    def list(
        self, ctx: RunContext, statuses: tuple[str, ...] | None = None
    ) -> list[Task]:
        items, _nxt = self.list_page(
            ctx.tenant_id,
            ctx.store_id,
            ctx.session_id,
            statuses=statuses,
            limit=10000,
            cursor=None,
        )
        return items

    def list_page(
        self,
        tenant_id: str,
        store_id: str,
        session_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 20,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[list[Task], tuple[datetime, str] | None]:
        sql = """
        SELECT * FROM agent_task
        WHERE tenant_id = %s AND store_id = %s AND session_id = %s
        """
        params: list = [tenant_id, store_id, session_id]
        if statuses:
            sql += " AND status = ANY(%s)"
            params.append(list(statuses))
        if cursor is not None:
            sql += " AND (created_at < %s OR (created_at = %s AND task_id < %s))"
            params.extend([cursor[0], cursor[0], cursor[1]])
        sql += " ORDER BY created_at DESC, task_id DESC LIMIT %s"
        params.append(limit + 1)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        tasks = [_row_to_task(row) for row in rows]
        extra = len(tasks) > limit
        page = tasks[:limit]
        nxt = _page_key(page[-1]) if extra and page else None
        return page, nxt

    def count_by_status(self, tenant_id: str, store_id: str) -> dict[str, int]:
        sql = """
        SELECT status, COUNT(*) AS n
        FROM agent_task
        WHERE tenant_id = %s AND store_id = %s
        GROUP BY status
        """
        counts = {status: 0 for status in TASK_STATUSES}
        with self._connect() as conn:
            rows = conn.execute(sql, (tenant_id, store_id)).fetchall()
        for row in rows:
            status = row["status"]
            if status in counts:
                counts[status] = int(row["n"])
        return counts

    def mark_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        payload: dict,
        *,
        waiting_expires_at: datetime | None = None,
    ) -> bool:
        from psycopg.types.json import Jsonb

        sql = """
        UPDATE agent_task
        SET status = 'waiting', interrupt_payload = %s, updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = %s
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'running'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql,
                (
                    Jsonb(payload),
                    waiting_expires_at,
                    task_id,
                    ctx.tenant_id,
                    ctx.store_id,
                    ctx.session_id,
                ),
            ).fetchone()
            conn.commit()
        return row is not None

    def claim_waiting(
        self,
        ctx: RunContext,
        task_id: str,
        *,
        owner: str = "",
        lease_expires_at: datetime | None = None,
    ) -> bool:
        sql = """
        UPDATE agent_task
        SET status = 'running', updated_at = now(),
            owner = %s, lease_expires_at = %s, heartbeat_at = %s,
            waiting_expires_at = NULL
        WHERE task_id = %s
          AND tenant_id = %s
          AND store_id = %s
          AND session_id = %s
          AND status = 'waiting'
        RETURNING task_id
        """
        heartbeat = _now() if owner else None
        with self._connect() as conn:
            row = conn.execute(
                sql,
                (
                    owner or "",
                    lease_expires_at,
                    heartbeat,
                    task_id,
                    ctx.tenant_id,
                    ctx.store_id,
                    ctx.session_id,
                ),
            ).fetchone()
            conn.commit()
        return row is not None

    def mark_completed(self, ctx: RunContext, task_id: str, answer: str) -> bool:
        sql = """
        UPDATE agent_task
        SET status = 'completed', answer = %s, interrupt_payload = NULL,
            completed_at = now(), updated_at = now(), error = NULL,
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'running'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (answer, task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            ).fetchone()
            conn.commit()
        return row is not None

    def mark_failed(self, ctx: RunContext, task_id: str, error: str) -> bool:
        sql = """
        UPDATE agent_task
        SET status = 'failed', error = %s, updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'running'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (error, task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            ).fetchone()
            conn.commit()
        return row is not None

    def mark_cancelled(self, ctx: RunContext, task_id: str) -> bool:
        sql = """
        UPDATE agent_task
        SET status = 'cancelled', updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE task_id = %s AND tenant_id = %s AND store_id = %s AND session_id = %s
          AND status = 'waiting'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (task_id, ctx.tenant_id, ctx.store_id, ctx.session_id)
            ).fetchone()
            conn.commit()
        return row is not None

    def reconcile_running(self, ctx: RunContext) -> int:
        """只把当前 tenant/store/session 且无租约的 CLI running 任务标 failed。"""
        sql = """
        UPDATE agent_task
        SET status = 'failed', error = 'worker lost', updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE tenant_id = %s
          AND store_id = %s
          AND session_id = %s
          AND status = 'running'
          AND owner = ''
          AND lease_expires_at IS NULL
        """
        with self._connect() as conn:
            result = conn.execute(
                sql,
                (ctx.tenant_id, ctx.store_id, ctx.session_id),
            )
            conn.commit()
            return result.rowcount if result.rowcount is not None else 0

    def renew_lease(
        self, task_id: str, owner: str, now: datetime, new_expires_at: datetime
    ) -> bool:
        sql = """
        UPDATE agent_task
        SET lease_expires_at = %s, heartbeat_at = %s, updated_at = now()
        WHERE task_id = %s AND owner = %s AND status = 'running'
        RETURNING task_id
        """
        with self._connect() as conn:
            row = conn.execute(sql, (new_expires_at, now, task_id, owner)).fetchone()
            conn.commit()
        return row is not None

    def reap_expired_leases(self, now: datetime) -> int:
        sql = """
        UPDATE agent_task
        SET status = 'failed', error = 'lease expired', updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE status = 'running'
          AND lease_expires_at IS NOT NULL
          AND lease_expires_at < %s
        """
        with self._connect() as conn:
            result = conn.execute(sql, (now,))
            conn.commit()
            return result.rowcount if result.rowcount is not None else 0

    def expire_waiting(self, now: datetime) -> int:
        sql = """
        UPDATE agent_task
        SET status = 'expired', updated_at = now(),
            owner = '', lease_expires_at = NULL, heartbeat_at = NULL,
            waiting_expires_at = NULL
        WHERE status = 'waiting'
          AND waiting_expires_at IS NOT NULL
          AND waiting_expires_at < %s
        """
        with self._connect() as conn:
            result = conn.execute(sql, (now,))
            conn.commit()
            return result.rowcount if result.rowcount is not None else 0

    def cleanup_expired_idempotency(self, now: datetime) -> int:
        sql = "DELETE FROM agent_task_idempotency WHERE expires_at <= %s"
        with self._connect() as conn:
            result = conn.execute(sql, (now,))
            conn.commit()
            return result.rowcount if result.rowcount is not None else 0

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1")
            return True
        except Exception:  # noqa: BLE001
            return False

    def get_idempotency(
        self,
        tenant_id: str,
        store_id: str,
        operator_id: str,
        endpoint: str,
        idem_key: str,
        now: datetime,
    ) -> IdempotencyRecord | None:
        sql = """
        SELECT * FROM agent_task_idempotency
        WHERE tenant_id = %s AND store_id = %s AND operator_id = %s
          AND endpoint = %s AND idem_key = %s AND expires_at > %s
        """
        with self._connect() as conn:
            row = conn.execute(
                sql, (tenant_id, store_id, operator_id, endpoint, idem_key, now)
            ).fetchone()
        return _row_to_idem(row) if row else None

    def accept_chat(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        question: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]:
        from psycopg.errors import UniqueViolation

        sql_lock = """
        SELECT * FROM agent_task_idempotency
        WHERE tenant_id = %s AND store_id = %s AND operator_id = %s
          AND endpoint = 'chat' AND idem_key = %s
        FOR UPDATE
        """
        sql_insert = """
        INSERT INTO agent_task_idempotency (
            tenant_id, store_id, operator_id, endpoint, idem_key,
            request_hash, task_id, created_at, expires_at
        )
        VALUES (%s, %s, %s, 'chat', %s, %s, %s, %s, %s)
        """
        sql_delete = """
        DELETE FROM agent_task_idempotency
        WHERE tenant_id = %s AND store_id = %s AND operator_id = %s
          AND endpoint = 'chat' AND idem_key = %s
        """
        sql_task = """
        INSERT INTO agent_task (
            task_id, session_id, tenant_id, store_id, thread_id, status, question,
            owner, lease_expires_at, heartbeat_at
        )
        VALUES (%s, %s, %s, %s, %s, 'running', %s, %s, %s, %s)
        """
        with self._connect() as conn:
            try:
                existing = conn.execute(
                    sql_lock,
                    (ctx.tenant_id, ctx.store_id, operator_id, idem_key),
                ).fetchone()
                if existing is not None:
                    rec = _row_to_idem(existing)
                    if rec.expires_at > now:
                        if rec.request_hash != request_hash:
                            conn.commit()
                            return "conflict", None
                        task = self._get_in_conn(conn, rec.task_id, ctx.tenant_id, ctx.store_id)
                        conn.commit()
                        return "replay", task
                    conn.execute(
                        sql_delete,
                        (ctx.tenant_id, ctx.store_id, operator_id, idem_key),
                    )
                conn.execute(
                    sql_insert,
                    (
                        ctx.tenant_id,
                        ctx.store_id,
                        operator_id,
                        idem_key,
                        request_hash,
                        task_id,
                        now,
                        idem_expires_at,
                    ),
                )
                conn.execute(
                    sql_task,
                    (
                        task_id,
                        ctx.session_id,
                        ctx.tenant_id,
                        ctx.store_id,
                        task_id,
                        question,
                        owner or "",
                        lease_expires_at,
                        now if owner else None,
                    ),
                )
                conn.commit()
            except UniqueViolation:
                conn.rollback()
                rec = self.get_idempotency(
                    ctx.tenant_id, ctx.store_id, operator_id, "chat", idem_key, now
                )
                if rec is None:
                    return "conflict", None
                if rec.request_hash != request_hash:
                    return "conflict", None
                return "replay", self.get_by_task_id(rec.task_id, ctx.tenant_id, ctx.store_id)
        return "created", self.get(ctx, task_id)

    def accept_resume(
        self,
        ctx: RunContext,
        *,
        operator_id: str,
        idem_key: str,
        request_hash: str,
        task_id: str,
        owner: str,
        lease_expires_at: datetime | None,
        idem_expires_at: datetime,
        now: datetime,
    ) -> tuple[AcceptKind, Task | None]:
        from psycopg.errors import UniqueViolation

        sql_lock = """
        SELECT * FROM agent_task_idempotency
        WHERE tenant_id = %s AND store_id = %s AND operator_id = %s
          AND endpoint = 'resume' AND idem_key = %s
        FOR UPDATE
        """
        sql_insert = """
        INSERT INTO agent_task_idempotency (
            tenant_id, store_id, operator_id, endpoint, idem_key,
            request_hash, task_id, created_at, expires_at
        )
        VALUES (%s, %s, %s, 'resume', %s, %s, %s, %s, %s)
        """
        sql_delete = """
        DELETE FROM agent_task_idempotency
        WHERE tenant_id = %s AND store_id = %s AND operator_id = %s
          AND endpoint = 'resume' AND idem_key = %s
        """
        sql_claim = """
        UPDATE agent_task
        SET status = 'running', updated_at = now(),
            owner = %s, lease_expires_at = %s, heartbeat_at = %s,
            waiting_expires_at = NULL
        WHERE task_id = %s
          AND tenant_id = %s
          AND store_id = %s
          AND session_id = %s
          AND status = 'waiting'
        RETURNING *
        """
        with self._connect() as conn:
            try:
                existing = conn.execute(
                    sql_lock,
                    (ctx.tenant_id, ctx.store_id, operator_id, idem_key),
                ).fetchone()
                if existing is not None:
                    rec = _row_to_idem(existing)
                    if rec.expires_at > now:
                        if rec.request_hash != request_hash:
                            conn.commit()
                            return "conflict", None
                        task = self._get_in_conn(conn, rec.task_id, ctx.tenant_id, ctx.store_id)
                        conn.commit()
                        return "replay", task
                    conn.execute(
                        sql_delete,
                        (ctx.tenant_id, ctx.store_id, operator_id, idem_key),
                    )
                claimed = conn.execute(
                    sql_claim,
                    (
                        owner or "",
                        lease_expires_at,
                        _now() if owner else None,
                        task_id,
                        ctx.tenant_id,
                        ctx.store_id,
                        ctx.session_id,
                    ),
                ).fetchone()
                if claimed is None:
                    conn.commit()
                    return "rejected", None
                conn.execute(
                    sql_insert,
                    (
                        ctx.tenant_id,
                        ctx.store_id,
                        operator_id,
                        idem_key,
                        request_hash,
                        task_id,
                        now,
                        idem_expires_at,
                    ),
                )
                conn.commit()
                return "created", _row_to_task(claimed)
            except UniqueViolation:
                conn.rollback()
                rec = self.get_idempotency(
                    ctx.tenant_id, ctx.store_id, operator_id, "resume", idem_key, now
                )
                if rec is None or rec.request_hash != request_hash:
                    return "conflict", None
                return "replay", self.get_by_task_id(rec.task_id, ctx.tenant_id, ctx.store_id)

    def _get_in_conn(self, conn, task_id: str, tenant_id: str, store_id: str) -> Task | None:
        row = conn.execute(
            """
            SELECT * FROM agent_task
            WHERE task_id = %s AND tenant_id = %s AND store_id = %s
            """,
            (task_id, tenant_id, store_id),
        ).fetchone()
        return _row_to_task(row) if row else None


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


def _clear_lease() -> dict:
    return {
        "owner": "",
        "lease_expires_at": None,
        "heartbeat_at": None,
        "waiting_expires_at": None,
    }


def _page_key(task: Task) -> tuple[datetime, str]:
    created = task.created_at or datetime.min.replace(tzinfo=timezone.utc)
    return (created, task.task_id)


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
        "owner": task.owner,
        "lease_expires_at": task.lease_expires_at,
        "heartbeat_at": task.heartbeat_at,
        "waiting_expires_at": task.waiting_expires_at,
    }
    data.update(changes)
    return Task(**data)


def _row_to_task(row) -> Task:
    payload = row.get("interrupt_payload") if hasattr(row, "get") else row["interrupt_payload"]
    if payload is not None and not isinstance(payload, dict):
        payload = dict(payload)
    getter = row.get if hasattr(row, "get") else row.__getitem__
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
        completed_at=getter("completed_at"),
        owner=getter("owner") or "",
        lease_expires_at=getter("lease_expires_at"),
        heartbeat_at=getter("heartbeat_at"),
        waiting_expires_at=getter("waiting_expires_at"),
    )


def _row_to_idem(row) -> IdempotencyRecord:
    return IdempotencyRecord(
        tenant_id=row["tenant_id"],
        store_id=row["store_id"],
        operator_id=row["operator_id"],
        endpoint=row["endpoint"],
        idem_key=row["idem_key"],
        request_hash=row["request_hash"],
        task_id=row["task_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )
