"""短期记忆：进程内按会话保存最近 N 轮完整问答。

用途：给模型当「刚才聊了什么」；不落盘，进程退出即没。
输入：session_id + 完整 Turn。只接受成对结构，半轮进不来。
输出：最多 N 轮的 Turn 列表；第 N+1 轮进来时挤掉最旧一轮。累计轮次 total 用于触发长期归纳。
"""

from __future__ import annotations

import threading
import uuid
from collections import defaultdict, deque

from agent_app.memory.models import Turn

DEFAULT_TURNS = 10


class ShortTermMemory:
    """用途：按会话存最近 N 轮。输入：max_turns。输出：turns() / total() / epoch()。"""

    def __init__(self, max_turns: int = DEFAULT_TURNS) -> None:
        if max_turns < 1:
            raise ValueError("max_turns 必须 >= 1")
        self.max_turns = max_turns
        self._turns: dict[str, deque[Turn]] = defaultdict(
            lambda: deque(maxlen=self.max_turns)
        )
        self._total: dict[str, int] = defaultdict(int)
        self._epoch: dict[str, str] = {}
        self._lock = threading.RLock()

    def add(self, session_id: str, turn: Turn) -> tuple[Turn, Turn | None, int]:
        """用途：追加一轮。输入：会话 id + Turn。输出：(编号后的 Turn, 被挤出的一轮或 None, 累计轮次)。"""
        with self._lock:
            self._epoch.setdefault(session_id, uuid.uuid4().hex)
            total = self._total[session_id] + 1
            window = self._turns[session_id]
            evicted = window[0] if len(window) == self.max_turns else None
            indexed = turn.with_index(total)
            window.append(indexed)
            self._total[session_id] = total
            return indexed, evicted, total

    def turns(self, session_id: str) -> list[Turn]:
        """用途：读窗口。输入：session_id。输出：从旧到新的 Turn 列表（最多 max_turns）。"""
        with self._lock:
            return list(self._turns.get(session_id, ()))

    def total(self, session_id: str) -> int:
        """用途：该会话从启动到现在完整轮数。输入：session_id。输出：整数，用于 %10 触发归纳。"""
        with self._lock:
            return self._total.get(session_id, 0)

    def epoch(self, session_id: str) -> str:
        """用途：本进程内该会话的批次世代。输入：session_id。输出：重启后会换新值，避免 round_to 撞车。"""
        with self._lock:
            return self._epoch.setdefault(session_id, uuid.uuid4().hex)
