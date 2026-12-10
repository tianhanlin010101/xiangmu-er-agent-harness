"""会话记忆。P1 使用进程内 MemorySaver。"""

from langgraph.checkpoint.memory import MemorySaver


def make_saver() -> MemorySaver:
    return MemorySaver()
