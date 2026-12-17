"""装配检查点后端并管连接生命周期。

用途：给图 compile 一个 saver；postgres 时持有连接池，进程退出时 close。
输入：Settings.checkpointer / checkpoint_dsn / checkpoint_schema。
输出：CheckpointerRuntime 或 None（checkpointer=none）。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from langgraph.checkpoint.base import BaseCheckpointSaver

from agent_app.config import Settings

_SCHEMA = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONNECT_TIMEOUT = 3


@dataclass
class CheckpointerRuntime:
    """用途：saver + 可选关闭回调。输入：已 setup 的 saver。"""

    saver: BaseCheckpointSaver
    _close: Callable[[], None] | None = None

    def close(self) -> None:
        if self._close is not None:
            self._close()
            self._close = None


def build_checkpointer(settings: Settings) -> CheckpointerRuntime | None:
    """用途：按配置构造检查点。输入：Settings。输出：Runtime 或 None。"""
    if settings.checkpointer == "none":
        return None

    if settings.checkpointer == "memory":
        from langgraph.checkpoint.memory import InMemorySaver

        return CheckpointerRuntime(InMemorySaver())

    from langgraph.checkpoint.postgres import PostgresSaver
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    dsn = settings.checkpoint_dsn.strip() or settings.postgres_dsn.strip()
    if not dsn:
        raise RuntimeError("CHECKPOINTER=postgres 但未配置 CHECKPOINT_DSN / POSTGRES_DSN")

    schema = settings.checkpoint_schema.strip() or "langgraph"
    if not _SCHEMA.match(schema):
        raise ValueError(f"CHECKPOINT_SCHEMA 非法：{schema}")

    probe = psycopg.connect(
        dsn,
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
        connect_timeout=_CONNECT_TIMEOUT,
    )
    try:
        probe.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    finally:
        probe.close()

    def configure(conn) -> None:
        conn.execute(f'SET search_path TO "{schema}", public')

    pool = ConnectionPool(
        conninfo=dsn,
        min_size=1,
        max_size=4,
        timeout=_CONNECT_TIMEOUT,
        reconnect_timeout=_CONNECT_TIMEOUT,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "connect_timeout": _CONNECT_TIMEOUT,
        },
        configure=configure,
        check=ConnectionPool.check_connection,
        open=True,
    )
    try:
        saver = PostgresSaver(pool)
        saver.setup()
    except Exception:
        pool.close()
        raise

    return CheckpointerRuntime(saver, pool.close)
