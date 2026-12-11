"""图外后处理：从 messages 抽出 query_metric 结果，拼口径卡片。

用途：展示兜底。answer_metric 已保证 AIMessage 带口径时不再追加。
输入：模型回答 + 本轮 messages；可选 SemanticLayer 用来取指标名。
输出：原文，或原文后面追加「口径信息」。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from langchain_core.messages import HumanMessage, ToolMessage

from agent_app.semantic.executor import ROW_LIMIT

if TYPE_CHECKING:
    from agent_app.semantic.layer import SemanticLayer

CARD_LIMIT = 5


def query_metric_payloads(messages: list) -> list[dict]:
    """用途：扫描本轮消息。输入：graph 返回的 messages。输出：成功的 query_metric JSON（按出现顺序）。"""
    scoped = _current_turn(messages)
    id_to_name: dict[str, str] = {}
    out: list[dict] = []
    for message in scoped:
        for call in getattr(message, "tool_calls", None) or []:
            call_id = call.get("id") if isinstance(call, dict) else getattr(call, "id", None)
            name = call.get("name") if isinstance(call, dict) else getattr(call, "name", None)
            if call_id and name:
                id_to_name[str(call_id)] = str(name)
        if not isinstance(message, ToolMessage):
            continue
        name = (message.name or "") or id_to_name.get(message.tool_call_id, "")
        if name != "query_metric":
            continue
        payload = _parse_json(message.content)
        if payload is None or payload.get("error") or not payload.get("metric_id"):
            continue
        out.append(payload)
    return out


def append_metric_card(
    answer: str,
    messages: list,
    *,
    semantics: SemanticLayer | None = None,
) -> str:
    """用途：回答后追加口径卡片。输入：模型原文 + messages。输出：展示文本。无成功查询则原样返回。"""
    unique = _dedup(query_metric_payloads(messages))
    if not unique:
        return answer
    if all(_payload_in_answer(answer, item) for item in unique):
        return answer
    shown = unique[:CARD_LIMIT]
    extra = len(unique) - len(shown)
    card = _render_card(shown, semantics=semantics, extra=extra)
    text = answer.rstrip()
    if not text:
        return card
    return f"{text}\n\n{card}"


def _current_turn(messages: list) -> list:
    """用途：切到本轮。输入：全部 messages。输出：最后一条 HumanMessage 起的切片；没有 Human 则原列表。"""
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], HumanMessage):
            return messages[index:]
    return messages


def _payload_in_answer(answer: str, item: dict) -> bool:
    """正文已含该 payload 的 ID、定义、时间、结果时，不再追加卡片。"""
    metric_id = str(item.get("metric_id") or "")
    definition = str(item.get("definition") or "")
    time_range = str(item.get("time_range") or "")
    if not metric_id or metric_id not in answer:
        return False
    if definition and definition not in answer:
        return False
    if time_range and time_range not in answer:
        return False
    result = _result_line(item.get("rows"))
    if result and result not in answer:
        return False
    return True


def _dedup(payloads: list[dict]) -> list[dict]:
    seen: set[tuple[str, str]] = set()
    unique: list[dict] = []
    for item in payloads:
        key = (str(item.get("metric_id") or ""), str(item.get("time_range") or ""))
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def _render_card(payloads: list[dict], *, semantics, extra: int) -> str:
    lines = ["—— 口径信息 ——"]
    for payload in payloads:
        lines.extend(_render_item(payload, semantics))
    if extra:
        lines.append(f"另有 {extra} 条未展示")
    return "\n".join(lines)


def _render_item(payload: dict, semantics) -> list[str]:
    metric_id = str(payload["metric_id"])
    name = _metric_name(metric_id, semantics)
    head = f"- 指标：{name}（{metric_id}）" if name else f"- 指标：{metric_id}"
    lines = [head]
    result = _result_line(payload.get("rows"))
    if result:
        lines.append(f"  结果：{result}")
    definition = str(payload.get("definition") or "").strip()
    if definition:
        lines.append(f"  定义：{definition}")
    time_range = str(payload.get("time_range") or "").strip()
    if time_range:
        lines.append(f"  时间：{time_range}")
    note = _join_caveats(payload.get("caveats"))
    if note:
        lines.append(f"  注意：{note}")
    source = _source_line(payload.get("provenance"))
    if source:
        lines.append(f"  来源：{source}")
    if payload.get("truncated"):
        lines.append(f"  结果已截断（最多 {ROW_LIMIT} 行）")
    return lines


def _metric_name(metric_id: str, semantics) -> str:
    if semantics is None:
        return ""
    metric = semantics.get(metric_id)
    if metric is None:
        return ""
    return (metric.name or "").strip()


def _result_line(rows) -> str | None:
    if not isinstance(rows, list) or not rows:
        return None
    if len(rows) == 1:
        row = rows[0]
        if isinstance(row, dict) and "value" in row:
            return _fmt_number(row["value"])
        return "1 行"
    return f"共 {len(rows)} 行"


def _fmt_number(value) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.2f}"
    return str(value)


def _join_caveats(caveats) -> str:
    if isinstance(caveats, str):
        return caveats.strip()
    if isinstance(caveats, list):
        return "；".join(str(item).strip() for item in caveats if str(item).strip())
    return ""


def _source_line(provenance) -> str | None:
    if not isinstance(provenance, dict):
        return None
    tables = provenance.get("source_tables") or []
    if isinstance(tables, list):
        table_text = "、".join(str(item) for item in tables if item)
    else:
        table_text = str(tables).strip()
    who = str(provenance.get("confirmed_by") or "").strip()
    if table_text and who:
        return f"{table_text}（{who} 确认）"
    if table_text:
        return table_text
    if who:
        return f"{who} 确认"
    return None


def _parse_json(content) -> dict | None:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        return None
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
