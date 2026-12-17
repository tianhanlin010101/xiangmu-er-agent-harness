"""每满 10 轮：从对话抽出候选条目，再和当前态合并。

用途：把窗口里的规矩/偏好变成结构化 JSON，而不是一段流水账。
输入：Turn 列表或当前 MemoryEntry + 本批候选；需要 Chat 模型。
输出：{entries/upserts, deletes} 字典。模型失败时归纳给空候选、合并走时间比较规则。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import cast

from langchain_core.language_models import BaseChatModel

from agent_app.memory.condense import _load_json_object
from agent_app.memory.models import Kind, MemoryEntry, Turn

_LOG = logging.getLogger("agent_app.memory")

KINDS: tuple[Kind, ...] = ("rule", "preference", "persona", "fact")
KEY_RE = re.compile(r"^(rule|pref|preference|persona|fact)\.[a-z0-9_]{2,48}$")
KIND_BY_PREFIX = {
    "rule": "rule",
    "pref": "preference",
    "preference": "preference",
    "persona": "persona",
    "fact": "fact",
}

_INDUCE = """下面是一个会话最近 {count} 轮完整问答（第 {first}-{last} 轮）。
请提取值得长期记住的店铺共享条目（规则、偏好、人设、长期事实）。

{transcript}

只输出 JSON：
{{"entries":[{{"key":"pref.report_range","kind":"preference","value":"周报默认看近 7 天","confidence":0.9}}],"deletes":[]}}

要求：
1. key 用 kind.topic 的稳定命名，同类主题必须复用同一 key。
2. kind 只能是 rule / preference / persona / fact。
3. 用户明确否定的旧规则放进 deletes（写 mem_key）。
4. 把「上次/它/那个」换成具体对象；不要编造；不确定的不要输出。
5. 最多 8 条。没有就给空数组。"""

_MERGE = """把「当前有效记忆」和「本批候选」合并成增量。同主题必须复用已有 key。
同 key 冲突时取 updated_at 较新的；时间相同则本批胜出；候选比当前旧则忽略。
用户明确否定的放进 deletes。没有变化的不要输出。

当前有效：
{current}

本批候选：
{candidates}

只输出 JSON：
{{"upserts":[{{"key":"...","kind":"preference","value":"...","confidence":0.9,"updated_at":"..."}}],"deletes":[]}}"""


def induce_entries(turns: list[Turn], *, model: BaseChatModel) -> dict:
    """用途：从 10 轮对话抽条目。输入：turns。输出：{entries, deletes, summary}。"""
    if not turns:
        return {"entries": [], "deletes": [], "summary": ""}
    transcript = _transcript(turns)
    try:
        raw = model.invoke(
            [
                {
                    "role": "system",
                    "content": _INDUCE.format(
                        count=len(turns),
                        first=turns[0].index or 1,
                        last=turns[-1].index or len(turns),
                        transcript=transcript,
                    ),
                },
                {"role": "user", "content": "请输出 JSON。"},
            ]
        )
        data = _load_json_object(getattr(raw, "content", ""))
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("批次归纳失败，本批无候选: %s", exc)
        data = {}
    stamp = turns[-1].created_at
    entries = _parse_items(data.get("entries") or [], fallback_at=stamp)
    deletes = _parse_deletes(data.get("deletes") or [])
    return {
        "entries": [_item_dict(item) for item in entries],
        "deletes": deletes,
        "summary": transcript[:800],
    }


def merge_entries(
    current: list[MemoryEntry],
    candidates: dict,
    *,
    model: BaseChatModel,
) -> dict:
    """用途：当前态 ∩ 本批候选。输入：已有条目 + induce 的 dict。输出：{upserts, deletes}。"""
    payload = {
        "current": [_item_dict(item) for item in current],
        "candidates": candidates.get("entries") or [],
        "deletes": candidates.get("deletes") or [],
    }
    try:
        raw = model.invoke(
            [
                {
                    "role": "system",
                    "content": _MERGE.format(
                        current=json.dumps(payload["current"], ensure_ascii=False),
                        candidates=json.dumps(payload["candidates"], ensure_ascii=False),
                    ),
                },
                {"role": "user", "content": "请输出 JSON。"},
            ]
        )
        data = _load_json_object(getattr(raw, "content", ""))
        upserts = _fill_times(_parse_items(data.get("upserts") or []), current, candidates)
        deletes = _parse_deletes(data.get("deletes") or [])
        if upserts or deletes:
            return {"upserts": [_item_dict(item) for item in upserts], "deletes": deletes}
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("合并模型失败，改用确定性规则: %s", exc)
    return _deterministic_merge(current, candidates)


def _deterministic_merge(current: list[MemoryEntry], candidates: dict) -> dict:
    """用途：模型失败时的合并。输入：当前条目+候选 dict。输出：{upserts, deletes}。"""
    by_key = {item.mem_key: item for item in current}
    upserts: list[MemoryEntry] = []
    for raw in candidates.get("entries") or []:
        item = _one_item(raw)
        if item is None:
            continue
        old = by_key.get(item.mem_key)
        if old is None:
            upserts.append(item)
            continue
        old_at = old.updated_at
        new_at = item.updated_at
        if old_at is None or new_at is None or new_at >= old_at:
            upserts.append(item)
    deletes = _parse_deletes(candidates.get("deletes") or [])
    return {"upserts": [_item_dict(item) for item in upserts], "deletes": deletes}


def _fill_times(
    upserts: list[MemoryEntry],
    current: list[MemoryEntry],
    candidates: dict,
) -> list[MemoryEntry]:
    """用途：模型漏写时间时，从候选或当前态补上。输入：upserts。输出：带 updated_at 的条目。"""
    from_current = {item.mem_key: item.updated_at for item in current if item.updated_at}
    from_candidates: dict[str, datetime] = {}
    for raw in candidates.get("entries") or []:
        if not isinstance(raw, dict):
            continue
        key = str(raw.get("key") or raw.get("mem_key") or "").strip()
        stamp = _parse_dt(raw.get("updated_at"))
        if key and stamp is not None:
            from_candidates[key] = stamp
    filled: list[MemoryEntry] = []
    for item in upserts:
        if item.updated_at is not None:
            filled.append(item)
            continue
        filled.append(
            MemoryEntry(
                mem_key=item.mem_key,
                kind=item.kind,
                value=item.value,
                confidence=item.confidence,
                updated_at=from_candidates.get(item.mem_key) or from_current.get(item.mem_key),
            )
        )
    return filled


def _parse_items(raw_items, fallback_at: datetime | None = None) -> list[MemoryEntry]:
    """用途：校验模型抽出的条目。输入：dict 列表。输出：最多 8 条合法 MemoryEntry。"""
    items: list[MemoryEntry] = []
    for raw in raw_items:
        item = _one_item(raw, fallback_at=fallback_at)
        if item is not None:
            items.append(item)
    return items[:8]


def _one_item(raw, fallback_at: datetime | None = None) -> MemoryEntry | None:
    """用途：一条候选转对象。输入：含 key/kind/value 的 dict。输出：MemoryEntry 或 None。"""
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("key") or raw.get("mem_key") or "").strip()
    value = str(raw.get("value") or "").strip()
    if not KEY_RE.match(key) or not (2 <= len(value) <= 200):
        return None
    prefix = key.split(".", 1)[0]
    kind = str(raw.get("kind") or KIND_BY_PREFIX.get(prefix) or "")
    if kind == "pref":
        kind = "preference"
    if kind not in KINDS:
        return None
    try:
        confidence = float(raw.get("confidence") or 0.8)
    except (TypeError, ValueError):
        confidence = 0.8
    return MemoryEntry(
        mem_key=key,
        kind=cast(Kind, kind),
        value=value,
        confidence=confidence,
        updated_at=_parse_dt(raw.get("updated_at")) or fallback_at,
    )


def _parse_deletes(raw) -> list[str]:
    """用途：校验要作废的 key。输入：字符串列表。输出：合法 mem_key 列表。"""
    keys: list[str] = []
    if not isinstance(raw, list):
        return keys
    for item in raw:
        key = str(item).strip()
        if KEY_RE.match(key) and key not in keys:
            keys.append(key)
    return keys


def _item_dict(item: MemoryEntry) -> dict:
    """用途：条目转 JSON 字段。输入：MemoryEntry。输出：含 updated_at 的 dict。"""
    payload = {
        "key": item.mem_key,
        "kind": item.kind,
        "value": item.value,
        "confidence": item.confidence,
    }
    if item.updated_at is not None:
        payload["updated_at"] = item.updated_at.isoformat()
    return payload


def _parse_dt(value) -> datetime | None:
    """用途：把 JSON 时间收成 tz-aware。输入：isoformat 或 datetime。输出：datetime 或 None。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _transcript(turns: list[Turn]) -> str:
    """用途：把窗口拼成给模型看的对话稿。输入：Turn 列表。输出：带轮次号的纯文本。"""
    blocks: list[str] = []
    for turn in turns:
        stamp = turn.created_at.isoformat() if turn.created_at else ""
        blocks.append(
            f"第 {turn.index or '?'} 轮 {stamp}\n用户：{turn.human}\n助手：{turn.ai}"
        )
    return "\n\n".join(blocks)
