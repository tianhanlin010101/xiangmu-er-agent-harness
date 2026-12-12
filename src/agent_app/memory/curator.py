"""图外记忆程序：短期同步落 PG + 内存窗口；每 10 轮更新长期记忆。

用途：回答前写入短期（先 PG 后内存）；召回只读缓存，miss 再回源。
输入：RunContext + 本轮 messages（或 human/ai 文本）。
输出：after_turn → 入窗的 Turn 或 None；recall_block → <memory> 或空串。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.memory.condense import condense_turn
from agent_app.memory.long_term import LongTermStore
from agent_app.memory.models import MemoryEntry, MemorySnapshot, Turn
from agent_app.memory.pairing import extract_turn
from agent_app.memory.recall import render_block
from agent_app.memory.short_term import ShortTermMemory
from agent_app.memory.short_term_store import NullShortTermStore, ShortTermStore
from agent_app.memory.summarizer import induce_entries, merge_entries

_LOG = logging.getLogger("agent_app.memory")


class MemoryCurator:
    """用途：编排配对、浓缩、入窗、满 10 轮归纳并落库。输入见各方法。"""

    def __init__(
        self,
        settings: Settings,
        store: LongTermStore,
        model: BaseChatModel,
        *,
        short_term: ShortTermMemory | None = None,
        short_store: ShortTermStore | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.model = model
        self.short_term = short_term or ShortTermMemory(settings.window_turns)
        self.short_store = short_store or NullShortTermStore()
        self._lock = threading.RLock()
        self._short_loaded: set[tuple[str, str, str]] = set()
        self._long_cache: dict[tuple[str, str], list[MemoryEntry]] = {}

    def ensure_short_loaded(self, ctx: RunContext) -> None:
        """用途：缓存 miss 时从短期库 hydrate 窗口。输入：ctx。输出：无。"""
        key = _short_key(ctx)
        catch_up = False
        with self._lock:
            if key in self._short_loaded:
                return
            try:
                turns = self.short_store.load_recent(ctx, self.settings.window_turns)
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("短期记忆读取失败，本次按空窗口: %s", exc)
                turns = []
            self.short_term.hydrate(ctx.session_id, turns)
            self._short_loaded.add(key)
            every = self.settings.ltm_update_every
            total = self.short_term.total(ctx.session_id)
            catch_up = (
                self.settings.memory_enabled
                and self.store.available
                and total >= every
                and total % every == 0
            )
        if catch_up:
            self._catch_up_long_term(ctx)

    def ensure_long_loaded(self, ctx: RunContext) -> None:
        """用途：缓存 miss 时读当前长期条目。输入：ctx。输出：无。"""
        key = _long_key(ctx)
        with self._lock:
            if key in self._long_cache:
                return
            try:
                entries = self.store.load_active(ctx)
            except Exception as exc:  # noqa: BLE001
                _LOG.warning("长期记忆读取失败，本次不注入: %s", exc)
                return
            self._long_cache[key] = entries

    def invalidate_long(self, ctx: RunContext) -> None:
        """用途：长期更新后清缓存。输入：ctx。输出：无。"""
        with self._lock:
            self._long_cache.pop(_long_key(ctx), None)

    def recall_block(self, ctx: RunContext) -> str:
        """用途：给 memory_gate 用。输入：ctx。输出：<memory> 文本或空串。"""
        if not self.settings.memory_enabled:
            return ""
        self.ensure_long_loaded(ctx)
        entries = self._long_cache.get(_long_key(ctx), [])
        return render_block(
            entries,
            limit_tokens=self.settings.mem_inject_tokens,
            max_entries=self.settings.mem_max_entries,
            timezone_name=self.settings.memory_timezone,
        )

    def history(self, ctx: RunContext) -> list[Turn]:
        """用途：读短期窗口。输入：ctx。输出：最多 N 轮 Turn。"""
        self.ensure_short_loaded(ctx)
        return self.short_term.turns(ctx.session_id)

    def messages_for_model(
        self,
        ctx: RunContext,
        current: list[BaseMessage],
        *,
        recall: bool = True,
    ) -> list[BaseMessage]:
        """用途：拼给模型的对话。输入：窗口 + 本轮 messages。输出：Human/AI 交错列表。"""
        if not recall:
            return list(current)
        history: list[BaseMessage] = []
        for turn in self.history(ctx):
            history.append(HumanMessage(content=turn.human))
            history.append(AIMessage(content=turn.ai))
        return [*history, *current]

    def after_turn(self, ctx: RunContext, messages: list[BaseMessage]) -> Turn | None:
        """用途：图结束后写记忆。输入：本轮 messages。输出：入窗 Turn；不成对或失败则 None。"""
        turn = extract_turn(messages)
        if turn is None:
            _LOG.info("本轮不是完整的「人类 + 机器」对，已丢弃")
            return None
        try:
            return self.record_turn(ctx, turn.human, turn.ai, created_at=turn.created_at)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("短期记忆写入失败，已忽略本轮: %s", exc)
            return None

    def record_turn(
        self,
        ctx: RunContext,
        human: str,
        ai: str,
        *,
        created_at: datetime | None = None,
    ) -> Turn | None:
        """用途：先 PG 后内存；满 10 轮触发长期更新。输入：成对文本。输出：带编号的 Turn。"""
        if not human.strip() or not ai.strip():
            return None
        turn = Turn(
            human=human.strip(),
            ai=ai.strip(),
            created_at=created_at or datetime.now(timezone.utc),
        )
        if turn.chars > self.settings.turn_max_chars:
            turn = condense_turn(
                turn,
                limit=self.settings.turn_max_chars,
                model=self.model,
            )

        self.ensure_short_loaded(ctx)
        with self._lock:
            indexed = turn.with_index(self.short_term.total(ctx.session_id) + 1)
            if self.short_store.available:
                try:
                    self.short_store.append(ctx, indexed)
                except Exception as exc:  # noqa: BLE001
                    _LOG.warning("短期记忆未持久化，本轮不入窗: %s", exc)
                    return None
            self.short_term.append_indexed(ctx.session_id, indexed)
            total = self.short_term.total(ctx.session_id)
            batch = (
                self.short_term.turns(ctx.session_id)[-self.settings.ltm_update_every :]
                if total % self.settings.ltm_update_every == 0
                else None
            )

        if batch is not None:
            self._update_long_term(ctx, batch, total)
        return indexed

    def _catch_up_long_term(self, ctx: RunContext) -> None:
        """用途：重启后补未完成的长期归纳/合并。输入：已 hydrate 的 ctx。"""
        try:
            self._merge_pending(ctx)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("长期记忆待合并批次处理失败: %s", exc)
        every = self.settings.ltm_update_every
        total = self.short_term.total(ctx.session_id)
        if total < every or total % every != 0:
            return
        try:
            if self.store.has_batch(ctx, total):
                return
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("查询长期批次失败，跳过补跑: %s", exc)
            return
        batch = self.short_term.turns(ctx.session_id)[-every:]
        self._update_long_term(ctx, batch, total)

    def _update_long_term(self, ctx: RunContext, batch: list[Turn], total: int) -> None:
        """用途：归纳本批并插入 memory_batch。输入：最近 10 轮。输出：无（副作用写库）。"""
        if not self.settings.memory_enabled or not self.store.available:
            return
        if len(batch) < self.settings.ltm_update_every:
            _LOG.warning("待归纳轮次不足 %s，跳过本次长期记忆更新", self.settings.ltm_update_every)
            return
        round_to = batch[-1].index or total
        try:
            if self.store.has_batch(ctx, round_to):
                _LOG.debug("批次 round_to=%s 已存在，跳过插入", round_to)
                self._merge_pending(ctx)
                return
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("查询长期批次失败: %s", exc)
        occurred_at = batch[-1].created_at
        try:
            candidates = induce_entries(batch, model=self.model)
            for entry in candidates.get("entries") or []:
                if isinstance(entry, dict):
                    entry.setdefault("updated_at", occurred_at.isoformat())
            batch_id = self.store.insert_batch(
                ctx,
                round_from=batch[0].index or (total - len(batch) + 1),
                round_to=round_to,
                summary=json.dumps(candidates, ensure_ascii=False),
                session_epoch=self.short_term.epoch(ctx.session_id),
            )
            if batch_id is None:
                _LOG.debug("批次 round_to=%s 已存在，跳过插入", round_to)
            self._merge_pending(ctx)
            self.invalidate_long(ctx)
        except Exception as exc:  # noqa: BLE001
            _LOG.warning("长期记忆更新失败，跳过本次: %s", exc)

    def _merge_pending(self, ctx: RunContext) -> None:
        """用途：把未合并批次按时间顺序并进 memory_entry。输入：ctx。输出：无。"""
        pending = self.store.unmerged_batches(ctx)
        if not pending:
            return
        for item in pending:
            try:
                data = json.loads(item.summary) if item.summary else {}
            except json.JSONDecodeError:
                data = {}
            batch_at = item.created_at
            if batch_at is not None and batch_at.tzinfo is None:
                batch_at = batch_at.replace(tzinfo=timezone.utc)
            candidates = {"entries": [], "deletes": list(data.get("deletes") or [])}
            for entry in data.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                row = dict(entry)
                if "updated_at" not in row and batch_at is not None:
                    row["updated_at"] = batch_at.isoformat()
                candidates["entries"].append(row)
            current = self.store.load_active(ctx)
            merged = merge_entries(current, candidates, model=self.model)
            upserts = [
                MemoryEntry(
                    mem_key=raw["key"],
                    kind=raw["kind"],
                    value=raw["value"],
                    confidence=float(raw.get("confidence") or 0.8),
                    updated_at=_stamp(raw.get("updated_at"), batch_at),
                )
                for raw in merged.get("upserts") or []
            ]
            occurred_at = batch_at or datetime.now(timezone.utc)
            self.store.apply_merge(
                ctx,
                upserts=upserts,
                deletes=list(merged.get("deletes") or []),
                occurred_at=occurred_at,
                source_session=item.session_id or ctx.session_id,
                batch_ids=[item.id],
            )
            _LOG.info(
                "长期记忆已合并：upsert %s / delete %s / 批次 %s",
                len(upserts),
                len(merged.get("deletes") or []),
                item.id,
            )
        self.invalidate_long(ctx)

    def snapshot(self, ctx: RunContext) -> MemorySnapshot:
        """用途：--show-memory。输入：ctx。输出：窗口轮次 + 当前长期条目。"""
        self.ensure_short_loaded(ctx)
        self.ensure_long_loaded(ctx)
        entries = list(self._long_cache.get(_long_key(ctx), []))
        return MemorySnapshot(
            session_id=ctx.session_id,
            total_turns=self.short_term.total(ctx.session_id),
            window_turns=self.short_term.turns(ctx.session_id),
            entries=entries,
            store_available=self.store.available,
            store_reason=self.store.reason,
        )


def _short_key(ctx: RunContext) -> tuple[str, str, str]:
    return (ctx.tenant_id, ctx.store_id, ctx.session_id)


def _long_key(ctx: RunContext) -> tuple[str, str]:
    return (ctx.tenant_id, ctx.store_id)


def _stamp(raw, fallback: datetime | None) -> datetime | None:
    """用途：取条目自己的时间，缺省才用批次时间。输入：isoformat 或 datetime。输出：tz-aware。"""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if raw:
        try:
            stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return fallback
