"""记忆用的数据结构。不连库、不调模型。

用途：短期用 Turn（完整一问一答），长期用 MemoryEntry（当前有效条目）和 MemoryBatch（每 10 轮的归纳稿）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

Kind = Literal["rule", "preference", "persona", "fact"]


def utc_now() -> datetime:
    """用途：生成带时区的当前 UTC 时间。输入：无。输出：datetime。"""
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class Turn:
    """短期窗口里的一轮。

    用途：保证入窗的一定是人类+机器成对文本。
    输入：human / ai 非空字符串；index 由窗口分配；created_at 为回答完成时间（UTC）。
    输出：chars = 两侧字符数之和，用于 2000 字上限判断。
    """

    human: str
    ai: str
    index: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.human.strip():
            raise ValueError("Turn.human 不能为空")
        if not self.ai.strip():
            raise ValueError("Turn.ai 不能为空")
        stamp = self.created_at
        if stamp.tzinfo is None:
            object.__setattr__(self, "created_at", stamp.replace(tzinfo=timezone.utc))

    @property
    def chars(self) -> int:
        """用途：单轮体积。输入：无。输出：human+ai 字符数。"""
        return len(self.human) + len(self.ai)

    def with_index(self, index: int) -> Turn:
        """用途：写入窗口时打上累计轮次号。输入：index>=1。输出：新 Turn。"""
        return Turn(
            human=self.human,
            ai=self.ai,
            index=index,
            created_at=self.created_at,
        )


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    """长期记忆当前态的一条。

    用途：召回只读 superseded 为空的条目；同 mem_key 以 updated_at 新的为准。
    输入：mem_key（如 pref.report_range）、kind、value；按租户+店铺共享。
    输出：渲染成 [规则][时间] 正文。
    """

    mem_key: str
    kind: Kind
    value: str
    confidence: float = 0.8
    updated_at: datetime | None = None
    source_session: str = ""
    source_batch: int | None = None


@dataclass(frozen=True, slots=True)
class MemoryBatch:
    """一次「满 10 轮」的归纳批次，只追加不改写。

    用途：审计历史；merged_at 为空表示还没合并进 memory_entry。
    输入：session + session_epoch + 轮次范围 + summary（JSON 候选条目）。
    输出：id 供 memory_entry.source_batch 引用。
    """

    id: int
    session_id: str
    round_from: int
    round_to: int
    summary: str
    session_epoch: str = ""
    merged_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class MemorySnapshot:
    """调试快照：窗口轮次 + 当前有效长期条目。供 --show-memory 使用。"""

    session_id: str
    total_turns: int = 0
    window_turns: list[Turn] = field(default_factory=list)
    entries: list[MemoryEntry] = field(default_factory=list)
    store_available: bool = False
    store_reason: str = ""
