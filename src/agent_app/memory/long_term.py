"""长期记忆落库：memory_batch 只追加，memory_entry 保存当前有效条目。

用途：跨会话召回店铺规则/偏好。DSN 连不上则 NullLongTermStore，读写都空操作。
输入：RunContext（租户/店铺/会话）+ 批次摘要 / 待 upsert 条目。
输出：load_active → MemoryEntry 列表；insert_batch → 新 id 或 None（已存在）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from agent_app.deps import RunContext
from agent_app.memory.models import Kind, MemoryBatch, MemoryEntry

_LOG = logging.getLogger("agent_app.memory")

CONNECT_TIMEOUT = 3


class LongTermStore(Protocol):
    """用途：长期存储接口。输入/输出见各方法。available=False 时调用方跳过写入。"""

    available: bool
    reason: str

    def load_active(self, ctx: RunContext) -> list[MemoryEntry]:
        """输入：ctx。输出：当前有效条目。"""
        ...

    def has_batch(self, ctx: RunContext, round_to: int) -> bool:
        """输入：ctx + round_to。输出：该会话是否已有该 round_to 的批次（忽略 session_epoch）。"""
        ...

    def insert_batch(
        self,
        ctx: RunContext,
        *,
        round_from: int,
        round_to: int,
        summary: str,
        session_epoch: str,
    ) -> int | None:
        """输入：轮次范围 + JSON + 进程世代。输出：新 id 或 None。"""
        ...

    def unmerged_batches(self, ctx: RunContext) -> list[MemoryBatch]:
        """输入：ctx。输出：待合并批次。"""
        ...

    def apply_merge(
        self,
        ctx: RunContext,
        *,
        upserts: list[MemoryEntry],
        deletes: list[str],
        occurred_at: datetime,
        source_session: str,
        batch_ids: list[int],
    ) -> None:
        """输入：增量条目。输出：无。"""
        ...


class NullLongTermStore:
    """用途：无库时的空实现。输入：任意。输出：空列表 / None / False。"""

    available = False

    def __init__(self, reason: str = "未配置 POSTGRES_DSN") -> None:
        self.reason = reason

    def load_active(self, ctx: RunContext) -> list[MemoryEntry]:
        return []

    def has_batch(self, ctx: RunContext, round_to: int) -> bool:
        return False

    def insert_batch(
        self,
        ctx: RunContext,
        *,
        round_from: int,
        round_to: int,
        summary: str,
        session_epoch: str,
    ) -> int | None:
        return None

    def unmerged_batches(self, ctx: RunContext) -> list[MemoryBatch]:
        return []

    def apply_merge(self, ctx, *, upserts, deletes, occurred_at, source_session, batch_ids) -> None:
        return None


class PgLongTermStore:
    """用途：PostgreSQL 实现。输入：POSTGRES_DSN。输出：连接池 + 自动建表。"""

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
        with self._connect() as conn:
            _run_sql(conn, (folder / "001_init.sql").read_text(encoding="utf-8"))
            _migrate_existing(conn)
            conn.commit()

    def has_batch(self, ctx: RunContext, round_to: int) -> bool:
        """用途：补跑前判断。输入：ctx + round_to。输出：同会话是否已有该批次，不看 epoch。"""
        sql = """
        SELECT 1 FROM memory_batch
        WHERE tenant_id = %s AND store_id = %s AND session_id = %s AND round_to = %s
        LIMIT 1
        """
        with self._connect() as conn:
            row = conn.execute(
                sql,
                (ctx.tenant_id, ctx.store_id, ctx.session_id, round_to),
            ).fetchone()
        return row is not None

    def load_active(self, ctx: RunContext) -> list[MemoryEntry]:
        """用途：召回当前态。输入：ctx。输出：该租户+店铺、superseded 为空的条目。"""
        sql = """
        SELECT mem_key, kind, value, confidence, updated_at, source_session, source_batch
        FROM memory_entry
        WHERE tenant_id = %s AND store_id = %s AND superseded_at IS NULL
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (ctx.tenant_id, ctx.store_id)).fetchall()
        return [_entry(row) for row in rows]

    def insert_batch(
        self,
        ctx: RunContext,
        *,
        round_from: int,
        round_to: int,
        summary: str,
        session_epoch: str,
    ) -> int | None:
        """用途：追加一批归纳稿。输入：轮次范围 + summary JSON + 世代。输出：新 id；同世代同 round_to 已有则 None。"""
        sql = """
        INSERT INTO memory_batch
            (tenant_id, store_id, session_id, session_epoch, round_from, round_to, summary)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (tenant_id, store_id, session_id, session_epoch, round_to) DO NOTHING
        RETURNING id
        """
        with self._connect() as conn:
            row = conn.execute(
                sql,
                (
                    ctx.tenant_id,
                    ctx.store_id,
                    ctx.session_id,
                    session_epoch,
                    round_from,
                    round_to,
                    summary,
                ),
            ).fetchone()
            conn.commit()
        return None if row is None else int(row["id"])

    def unmerged_batches(self, ctx: RunContext) -> list[MemoryBatch]:
        """用途：待合并批次。输入：ctx（按店铺）。输出：merged_at 为空的 MemoryBatch，按 id 升序。"""
        sql = """
        SELECT id, session_id, session_epoch, round_from, round_to, summary, merged_at, created_at
        FROM memory_batch
        WHERE tenant_id = %s AND store_id = %s AND merged_at IS NULL
        ORDER BY id
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (ctx.tenant_id, ctx.store_id)).fetchall()
        return [
            MemoryBatch(
                id=int(row["id"]),
                session_id=row["session_id"],
                round_from=int(row["round_from"]),
                round_to=int(row["round_to"]),
                summary=row["summary"] or "",
                session_epoch=row.get("session_epoch") or "",
                merged_at=row["merged_at"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    def apply_merge(
        self,
        ctx: RunContext,
        *,
        upserts: list[MemoryEntry],
        deletes: list[str],
        occurred_at: datetime,
        source_session: str,
        batch_ids: list[int],
    ) -> None:
        """用途：把候选写进当前态。输入：upserts/deletes + 批次 id。输出：无；旧行标 superseded，新行插入。"""
        fallback = occurred_at if occurred_at.tzinfo else occurred_at.replace(tzinfo=timezone.utc)
        with self._connect() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (ctx.tenant_id, ctx.store_id),
            )
            current = {
                row["mem_key"]: row
                for row in conn.execute(
                    """
                    SELECT id, mem_key, updated_at
                    FROM memory_entry
                    WHERE tenant_id = %s AND store_id = %s AND superseded_at IS NULL
                    """,
                    (ctx.tenant_id, ctx.store_id),
                ).fetchall()
            }
            source_batch = batch_ids[-1] if batch_ids else None
            for item in upserts:
                stamp = item.updated_at or fallback
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                old = current.get(item.mem_key)
                if old is not None:
                    old_at = old["updated_at"]
                    aware_old = _aware(old_at)
                    if aware_old is not None and aware_old > stamp:
                        continue
                    conn.execute(
                        """
                        UPDATE memory_entry SET superseded_at = now()
                        WHERE id = %s AND superseded_at IS NULL
                        """,
                        (old["id"],),
                    )
                inserted = conn.execute(
                    """
                    INSERT INTO memory_entry (
                        tenant_id, store_id, mem_key, kind, value,
                        confidence, updated_at, source_session, source_batch
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        ctx.tenant_id,
                        ctx.store_id,
                        item.mem_key,
                        item.kind,
                        item.value,
                        item.confidence,
                        stamp,
                        source_session,
                        source_batch,
                    ),
                ).fetchone()
                current[item.mem_key] = {
                    "id": inserted["id"] if inserted else None,
                    "updated_at": stamp,
                }
            for mem_key in deletes:
                conn.execute(
                    """
                    UPDATE memory_entry SET superseded_at = now()
                    WHERE tenant_id = %s AND store_id = %s AND mem_key = %s
                      AND superseded_at IS NULL
                    """,
                    (ctx.tenant_id, ctx.store_id, mem_key),
                )
            if batch_ids:
                conn.execute(
                    "UPDATE memory_batch SET merged_at = now() WHERE id = ANY(%s)",
                    (batch_ids,),
                )
            conn.commit()


def build_store(dsn: str) -> LongTermStore:
    """用途：选存储实现。输入：DSN 字符串。输出：Pg 或 Null（超时/认证失败不抛给调用方）。"""
    if not dsn.strip():
        return NullLongTermStore("未配置 POSTGRES_DSN")
    try:
        return PgLongTermStore(dsn)
    except Exception as exc:  # noqa: BLE001
        reason = _connect_reason(exc)
        _LOG.warning("PostgreSQL 不可用（%s），长期记忆降级为空存储", reason)
        return NullLongTermStore(reason)


def _entry(row) -> MemoryEntry:
    """用途：库行转对象。输入：dict 行。输出：MemoryEntry。"""
    kind: Kind = row["kind"]
    return MemoryEntry(
        mem_key=row["mem_key"],
        kind=kind,
        value=row["value"],
        confidence=float(row.get("confidence") or 0.8),
        updated_at=_aware(row.get("updated_at")),
        source_session=row.get("source_session") or "",
        source_batch=row.get("source_batch"),
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _migrate_existing(conn) -> None:
    """用途：把旧库从双作用域改成店铺共享，并补 session_epoch。输入：已有连接。输出：无。"""
    entry_cols = _columns(conn, "memory_entry")
    if "scope" in entry_cols:
        conn.execute(
            """
            UPDATE memory_entry SET superseded_at = now()
            WHERE scope = 'session' AND superseded_at IS NULL
            """
        )
        conn.execute("DROP INDEX IF EXISTS memory_entry_current_uniq")
        conn.execute("ALTER TABLE memory_entry DROP COLUMN IF EXISTS scope")
        conn.execute("ALTER TABLE memory_entry DROP COLUMN IF EXISTS session_id")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS memory_entry_current_uniq
            ON memory_entry (tenant_id, store_id, mem_key)
            WHERE superseded_at IS NULL
            """
        )

    batch_cols = _columns(conn, "memory_batch")
    if "session_epoch" not in batch_cols:
        conn.execute(
            "ALTER TABLE memory_batch ADD COLUMN session_epoch text NOT NULL DEFAULT 'legacy'"
        )
        conn.execute(
            "ALTER TABLE memory_batch DROP CONSTRAINT IF EXISTS "
            "memory_batch_tenant_id_store_id_session_id_round_to_key"
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS memory_batch_epoch_uniq
            ON memory_batch (tenant_id, store_id, session_id, session_epoch, round_to)
            """
        )


def _columns(conn, table: str) -> set[str]:
    rows = conn.execute(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s
        """,
        (table,),
    ).fetchall()
    return {row["column_name"] for row in rows}


def _run_sql(conn, script: str) -> None:
    for statement in script.split(";"):
        sql = statement.strip()
        if sql:
            conn.execute(sql)


def _connect_reason(exc: BaseException) -> str:
    text = str(exc).splitlines()[0]
    lowered = text.lower()
    if "timeout" in lowered or "timed out" in lowered:
        return "连接超时"
    if "password" in lowered or "authentication" in lowered or "auth" in lowered:
        return "认证失败"
    if "refused" in lowered or "could not connect" in lowered:
        return "连接失败"
    return "连接失败"
