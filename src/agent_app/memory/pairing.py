"""从图产出的 messages 里抽出完整「人类 + 机器」一轮。

用途：不成对的轮次直接丢掉，避免半轮进短期窗口。
输入：LangGraph 本轮 messages（可含工具往返）。
输出：Turn 或 None。工具消息、带 tool_calls 的中间 AI 不进入 Turn。
"""

from __future__ import annotations

from datetime import datetime, timezone

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from agent_app.memory.models import Turn


def extract_turn(messages: list[BaseMessage], *, index: int = 0) -> Turn | None:
    """用途：取最后一条人类问题 + 其后最后一条无 tool_calls 的回答。输入：messages。输出：Turn 或 None。"""
    human_at = _last_human_index(messages)
    if human_at is None:
        return None

    human = message_text(messages[human_at]).strip()
    if not human:
        return None

    ai = ""
    for message in reversed(messages[human_at + 1 :]):
        if not isinstance(message, AIMessage):
            continue
        if getattr(message, "tool_calls", None):
            continue
        text = message_text(message).strip()
        if text:
            ai = text
            break

    if not ai:
        return None
    return Turn(
        human=human,
        ai=ai,
        index=index,
        created_at=datetime.now(timezone.utc),
    )


def message_text(message: BaseMessage) -> str:
    """用途：把 content 收成纯文本。输入：一条消息。输出：str，无内容则空串。"""
    content = message.content
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
        return "".join(parts)
    return str(content)


def _last_human_index(messages: list[BaseMessage]) -> int | None:
    """用途：找本轮用户问题起点。输入：messages。输出：下标或 None。"""
    for position in range(len(messages) - 1, -1, -1):
        if isinstance(messages[position], HumanMessage):
            return position
    return None
