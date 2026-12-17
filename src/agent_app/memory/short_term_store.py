"""短期轮次存储：PG 是事实源；无 DSN 时 Null 只让内存窗口工作。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Protocol

from agent_app.deps import RunContext
from agent_app.memory.long_term import CONNECT_TIMEOUT, _connect_reason
from agent_app.memory.models import Turn

_LOG = logging.getLogger("agent_app.memory")


class ShortTermStore(Protocol):
    """用途：短期落库接口。available=False 时调用方只写内存。"""

    available: bool
    reason: str

    def load_recent(self, ctx: RunContext, limit: int) -> list[Turn]: ...

    def append(self, ctx: RunContext, turn: Turn) -> None: ...


class NullShortTermStore:
    """用途：未配置或连不上 PG。load 空列表；append 空操作。"""

    available = False

    def __init__(self, reason: str = "未配置 POSTGRES_DSN") -> None:
        self.reason = reason

    def load_recent(self, ctx: RunContext, limit: int) -> list[Turn]:
        return []

    def append(self, ctx: RunContext, turn: Turn) -> None:
        return None


class FakeShortStore:
    """用途：单测内存事实源。按 ctx 键保存全部轮次。"""

    available = True
    reason = ""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], list[Turn]] = {}
        self.load_calls = 0
        self.append_calls = 0
        self.fail_append = False

    def load_recent(self, ctx: RunContext, limit: int) -> list[Turn]:
        self.load_calls += 1
        rows = list(self.rows.get(_key(ctx), ()))
        rows.sort(key=lambda item: item.index)
        if limit < 1:
            return []
        return rows[-limit:]

    def append(self, ctx: RunContext, turn: Turn) -> None:
        self.append_calls += 1
        if self.fail_append:
            raise RuntimeError("fake_short_store_append_failed")
        bucket = self.rows.setdefault(_key(ctx), [])
        indexed = turn.with_index(turn.index)
        bucket.append(indexed)
        bucket.sort(key=lambda item: item.index)


class PgShortTermStore:
    """用途：memory_turn 同步插入。输入：POSTGRES_DSN。"""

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
        script = (folder / "002_short_term.sql").read_text(encoding="utf-8")
        with self._connect() as conn:
            for statement in script.split(";"):
                sql = statement.strip()
                if sql:
                    conn.execute(sql)
            conn.commit()

    def load_recent(self, ctx: RunContext, limit: int) -> list[Turn]:
        sql = """
        SELECT turn_index, human, ai, created_at
        FROM memory_turn
        WHERE tenant_id = %s AND store_id = %s AND session_id = %s
        ORDER BY turn_index DESC
        LIMIT %s
        """
        with self._connect() as conn:
            rows = conn.execute(
                sql,
                (ctx.tenant_id, ctx.store_id, ctx.session_id, limit),
            ).fetchall()
        turns = [
            Turn(
                human=row["human"],
                ai=row["ai"],
                index=int(row["turn_index"]),
                created_at=row["created_at"],
            )
            for row in rows
        ]
        turns.sort(key=lambda item: item.index)
        return turns

    def append(self, ctx: RunContext, turn: Turn) -> None:
        sql = """
        INSERT INTO memory_turn (
            tenant_id, store_id, session_id, turn_index, human, ai, created_at
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    ctx.tenant_id,
                    ctx.store_id,
                    ctx.session_id,
                    turn.index,
                    turn.human,
                    turn.ai,
                    turn.created_at,
                ),
            )
            conn.commit()


def build_short_store(dsn: str) -> ShortTermStore:
    """用途：选短期存储。输入：DSN。输出：Pg 或 Null。"""
    if not dsn.strip():
        return NullShortTermStore("未配置 POSTGRES_DSN")
    try:
        return PgShortTermStore(dsn)
    except Exception as exc:  # noqa: BLE001
        reason = _connect_reason(exc)
        _LOG.warning("PostgreSQL 不可用（%s），短期记忆仅保留进程内窗口", reason)
        return NullShortTermStore(reason)


def _key(ctx: RunContext) -> tuple[str, str, str]:
    return (ctx.tenant_id, ctx.store_id, ctx.session_id)
