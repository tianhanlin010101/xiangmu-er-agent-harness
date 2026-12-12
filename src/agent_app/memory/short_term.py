"""短期记忆：按会话在内存里保留最近 N 轮。全量轮次由 ShortTermStore 落 PG。

用途：给模型当「刚才聊了什么」。进程内 deque 只是窗口；total 从已落库的 turn_index 恢复。
输入：session_id + 带 index 的 Turn。
输出：最多 N 轮；hydrate 后 total 为窗口中最大 index（即该会话累计轮次）。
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

    def hydrate(self, session_id: str, turns: list[Turn]) -> None:
        """用途：用已按 index 排好的轮次覆盖窗口。输入：session + turns。输出：total = max(index)。"""
        with self._lock:
            self._epoch.setdefault(session_id, uuid.uuid4().hex)
            window: deque[Turn] = deque(maxlen=self.max_turns)
            ordered = sorted(turns, key=lambda item: item.index)
            for turn in ordered:
                window.append(turn)
            self._turns[session_id] = window
            self._total[session_id] = max((item.index for item in ordered), default=0)

    def append_indexed(self, session_id: str, turn: Turn) -> None:
        """用途：写入已编号的一轮。输入：session + Turn.index>=1。输出：窗口更新，total 取更大的 index。"""
        if turn.index < 1:
            raise ValueError("turn.index 必须 >= 1")
        with self._lock:
            self._epoch.setdefault(session_id, uuid.uuid4().hex)
            self._turns[session_id].append(turn)
            current = self._total[session_id]
            self._total[session_id] = max(current, turn.index)

    def turns(self, session_id: str) -> list[Turn]:
        """用途：读窗口。输入：session_id。输出：从旧到新的 Turn 列表（最多 max_turns）。"""
        with self._lock:
            return list(self._turns.get(session_id, ()))

    def total(self, session_id: str) -> int:
        """用途：该会话累计完整轮数（来自最大 turn_index）。输入：session_id。输出：整数。"""
        with self._lock:
            return self._total.get(session_id, 0)

    def epoch(self, session_id: str) -> str:
        """用途：本进程内该会话的批次世代。输入：session_id。输出：hydrate 后保持，新会话才新建。"""
        with self._lock:
            return self._epoch.setdefault(session_id, uuid.uuid4().hex)
