"""只读执行认证 SQL。PgRunner 连库；FakeRunner 给单测；NullRunner 表示无库。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Protocol

ROW_LIMIT = 1000


class QueryRunner(Protocol):
    def run(self, sql: str, params: dict) -> tuple[list[dict], bool]: ...


class FakeRunner:
    """用途：断网单测。输入：构造时给定 rows。输出：(至多 1000 行, 是否截断)。"""

    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = rows if rows is not None else [{"month": "2026-11-01", "value": 7800}]
        self.calls: list[tuple[str, dict]] = []

    def run(self, sql: str, params: dict) -> tuple[list[dict], bool]:
        self.calls.append((sql, dict(params)))
        raw = [dict(row) for row in self.rows]
        truncated = len(raw) > ROW_LIMIT
        return raw[:ROW_LIMIT], truncated


class NullRunner:
    """用途：未配置或连不上 PG。输入：任意。输出：抛 no_database。匹配口径不受影响。"""

    def run(self, sql: str, params: dict) -> tuple[list[dict], bool]:
        raise RuntimeError("no_database")


class PgRunner:
    """用途：对 semantic_demo 跑只读 SELECT。输入：DSN。输出：(至多 1000 行, 是否截断)。"""

    def __init__(self, dsn: str) -> None:
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        probe = psycopg.connect(dsn, row_factory=dict_row, connect_timeout=3)
        probe.close()
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=4,
            timeout=3,
            reconnect_timeout=3,
            kwargs={"connect_timeout": 3, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
            open=True,
        )

    def run(self, sql: str, params: dict) -> tuple[list[dict], bool]:
        """用途：只读执行。输入：认证 SQL + 参数。输出：(至多 1000 行, 是否还有更多)。"""
        with self._pool.connection() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")
                conn.execute("SET TIME ZONE 'Asia/Shanghai'")
                cur = conn.execute(sql, params)
                raw = cur.fetchmany(ROW_LIMIT + 1)
        truncated = len(raw) > ROW_LIMIT
        return [_normalize(row) for row in raw[:ROW_LIMIT]], truncated


def _normalize(row) -> dict:
    out: dict = {}
    for key, value in dict(row).items():
        if isinstance(value, Decimal):
            out[key] = float(value)
        elif isinstance(value, datetime):
            out[key] = value.isoformat()
        elif isinstance(value, date):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out
