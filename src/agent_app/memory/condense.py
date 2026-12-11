"""单轮超过字符上限时压到上限以内。

用途：工具长输出不要撑爆短期窗口。
输入：Turn + limit（默认 2000）+ 模型。
输出：chars <= limit 的 Turn；模型失败则硬截断，保证永不超限。
"""

from __future__ import annotations

import json
import logging
import re

from langchain_core.language_models import BaseChatModel

from agent_app.memory.models import Turn

_LOG = logging.getLogger("agent_app.memory")

MIN_HUMAN_CHARS = 200
AI_SHARE = 0.65
CUT_MARK = "…(略)"

_PROMPT = """把下面这一轮对话压缩成可存入短期记忆的版本。

用户消息（{human_chars} 字）：
{human}

助手消息（{ai_chars} 字）：
{ai}

要求：
1. 只输出 JSON：{{"human": "...", "ai": "..."}}，不要任何解释或代码块。
2. human 不超过 {human_budget} 字，ai 不超过 {ai_budget} 字，两者合计不超过 {total} 字。
3. 保留结论、关键数字、实体（SKU / 订单号 / 日期）、用户明确的要求、未决问题。
4. 删除寒暄、重复解释、工具的原始输出细节；不要编造。
5. 某一侧没有超过预算时可以原样保留，不要改写。"""


def condense_turn(turn: Turn, *, limit: int, model: BaseChatModel) -> Turn:
    """用途：压缩一轮。输入：超长 Turn。输出：同 index/时间戳、正文缩短后的 Turn。"""
    if turn.chars <= limit:
        return turn
    if limit < 20:
        raise ValueError("limit 过小，无法保证一轮对话的完整性")

    human_budget = min(
        len(turn.human),
        max(MIN_HUMAN_CHARS, limit - min(len(turn.ai), int(limit * AI_SHARE))),
    )
    ai_budget = limit - human_budget

    human = turn.human
    ai = turn.ai
    try:
        raw = model.invoke(
            [
                {
                    "role": "system",
                    "content": _PROMPT.format(
                        human_chars=len(human),
                        ai_chars=len(ai),
                        human=human,
                        ai=ai,
                        human_budget=human_budget,
                        ai_budget=ai_budget,
                        total=limit,
                    ),
                },
                {"role": "user", "content": "请输出 JSON。"},
            ]
        )
        data = _load_json_object(getattr(raw, "content", ""))
        human = _text(data.get("human")) or human
        ai = _text(data.get("ai")) or ai
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("单轮浓缩失败，退化为截断: %s", exc)

    human = _clip(human, human_budget)
    ai = _clip(ai, max(0, limit - len(human)))
    return Turn(
        human=human,
        ai=ai,
        index=turn.index,
        created_at=turn.created_at,
    )


def _load_json_object(raw) -> dict:
    """用途：从模型回复抠 JSON 对象。输入：content。输出：dict，失败给空。"""
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            return {}
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return {}
    return data if isinstance(data, dict) else {}


def _text(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _clip(text: str, budget: int) -> str:
    """用途：硬截断保底。输入：文本+字数。输出：不超过 budget 的字符串。"""
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    if budget <= len(CUT_MARK):
        return text[:budget]
    return text[: budget - len(CUT_MARK)] + CUT_MARK
