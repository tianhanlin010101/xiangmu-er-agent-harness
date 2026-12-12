"""装配检查点后端并管连接生命周期。

用途：给图 compile 一个 saver；postgres 时持有连接，进程退出时 close。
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

    dsn = settings.checkpoint_dsn.strip() or settings.postgres_dsn.strip()
    if not dsn:
        raise RuntimeError("CHECKPOINTER=postgres 但未配置 CHECKPOINT_DSN / POSTGRES_DSN")

    schema = settings.checkpoint_schema.strip() or "langgraph"
    if not _SCHEMA.match(schema):
        raise ValueError(f"CHECKPOINT_SCHEMA 非法：{schema}")

    conn = psycopg.connect(
        dsn,
        autocommit=True,
        prepare_threshold=0,
        row_factory=dict_row,
    )
    try:
        conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        conn.execute(f'SET search_path TO "{schema}", public')
        saver = PostgresSaver(conn)
        saver.setup()
    except Exception:
        conn.close()
        raise

    return CheckpointerRuntime(saver, conn.close)
