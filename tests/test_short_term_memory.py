from dataclasses import dataclass, field
from datetime import datetime, timezone

from langchain_core.messages import AIMessage, HumanMessage

from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.memory.curator import MemoryCurator
from agent_app.memory.long_term import NullLongTermStore
from agent_app.memory.models import MemoryBatch, MemoryEntry, Turn
from agent_app.memory.short_term import ShortTermMemory
from agent_app.memory.short_term_store import FakeShortStore

CTX = RunContext(tenant_id="t", store_id="s", session_id="sess-a", request_id="r")
CTX_B = RunContext(tenant_id="t", store_id="s", session_id="sess-b", request_id="r")


class JsonModel:
    def invoke(self, messages, config=None, **kwargs):
        return AIMessage(
            content=(
                '{"entries":[{"key":"fact.demo","kind":"fact",'
                '"value":"店铺用中文周报","confidence":0.9}],'
                '"upserts":[{"key":"fact.demo","kind":"fact",'
                '"value":"店铺用中文周报","confidence":0.9}],'
                '"deletes":[]}'
            )
        )


@dataclass
class FakeLongTermStore:
    available: bool = True
    reason: str = ""
    active: list[MemoryEntry] = field(default_factory=list)
    batches: list[MemoryBatch] = field(default_factory=list)
    load_calls: int = 0
    _next_id: int = 1

    def load_active(self, ctx: RunContext) -> list[MemoryEntry]:
        self.load_calls += 1
        return list(self.active)

    def has_batch(self, ctx: RunContext, round_to: int) -> bool:
        return any(
            item.session_id == ctx.session_id and item.round_to == round_to
            for item in self.batches
        )

    def insert_batch(
        self,
        ctx: RunContext,
        *,
        round_from: int,
        round_to: int,
        summary: str,
        session_epoch: str,
    ) -> int | None:
        if self.has_batch(ctx, round_to):
            return None
        item = MemoryBatch(
            id=self._next_id,
            session_id=ctx.session_id,
            round_from=round_from,
            round_to=round_to,
            summary=summary,
            session_epoch=session_epoch,
            created_at=datetime.now(timezone.utc),
        )
        self._next_id += 1
        self.batches.append(item)
        return item.id

    def unmerged_batches(self, ctx: RunContext) -> list[MemoryBatch]:
        return [item for item in self.batches if item.merged_at is None]

    def apply_merge(
        self,
        ctx,
        *,
        upserts,
        deletes,
        occurred_at,
        source_session,
        batch_ids,
    ) -> None:
        by_key = {item.mem_key: item for item in self.active}
        for item in upserts:
            by_key[item.mem_key] = item
        for mem_key in deletes:
            by_key.pop(mem_key, None)
        self.active = list(by_key.values())
        done = set(batch_ids)
        self.batches = [
            MemoryBatch(
                id=item.id,
                session_id=item.session_id,
                round_from=item.round_from,
                round_to=item.round_to,
                summary=item.summary,
                session_epoch=item.session_epoch,
                merged_at=occurred_at if item.id in done else item.merged_at,
                created_at=item.created_at,
            )
            for item in self.batches
        ]


def _settings(**kwargs) -> Settings:
    return Settings(llm_api_key="sk-test", postgres_dsn="", **kwargs)


def _curator(short=None, long=None, window=10) -> MemoryCurator:
    return MemoryCurator(
        _settings(window_turns=window, ltm_update_every=10, memory_enabled=True),
        long or NullLongTermStore(),
        JsonModel(),
        short_term=ShortTermMemory(window),
        short_store=short or FakeShortStore(),
    )


def _fill(curator: MemoryCurator, count: int, ctx: RunContext = CTX) -> None:
    for index in range(1, count + 1):
        stored = curator.record_turn(ctx, f"问{index}", f"答{index}")
        assert stored is not None
        assert stored.index == index


def test_twelve_turns_keep_latest_ten() -> None:
    store = FakeShortStore()
    curator = _curator(short=store)
    _fill(curator, 12)
    assert len(store.rows[_key(CTX)]) == 12
    window = curator.history(CTX)
    assert [item.index for item in window] == list(range(3, 13))
    assert curator.short_term.total(CTX.session_id) == 12


def test_new_curator_restores_window() -> None:
    store = FakeShortStore()
    first = _curator(short=store)
    _fill(first, 12)
    second = _curator(short=store)
    window = second.history(CTX)
    assert [item.index for item in window] == list(range(3, 13))
    assert second.short_term.total(CTX.session_id) == 12


def test_sessions_do_not_mix() -> None:
    curator = _curator()
    curator.record_turn(CTX, "问A", "答A")
    curator.record_turn(CTX_B, "问B", "答B")
    assert curator.history(CTX)[0].human == "问A"
    assert curator.history(CTX_B)[0].human == "问B"


def test_recall_false_skips_history_and_block() -> None:
    curator = _curator()
    curator.record_turn(CTX, "旧问", "旧答")
    current = [HumanMessage(content="新问")]
    with_history = curator.messages_for_model(CTX, current, recall=True)
    assert [item.content for item in with_history] == ["旧问", "旧答", "新问"]
    assert curator.messages_for_model(CTX, current, recall=False) == current


def test_short_load_recent_once() -> None:
    store = FakeShortStore()
    curator = _curator(short=store)
    curator.record_turn(CTX, "问1", "答1")
    assert store.load_calls == 1
    curator.history(CTX)
    curator.history(CTX)
    assert store.load_calls == 1


def test_long_cache_loads_once_until_invalidate() -> None:
    long = FakeLongTermStore()
    curator = _curator(long=long)
    curator.recall_block(CTX)
    curator.recall_block(CTX)
    assert long.load_calls == 1
    _fill(curator, 10)
    assert long.batches
    after_fill = long.load_calls
    curator.recall_block(CTX)
    curator.recall_block(CTX)
    assert long.load_calls == after_fill + 1


def test_short_append_failure_does_not_touch_window() -> None:
    store = FakeShortStore()
    store.fail_append = True
    curator = _curator(short=store)
    assert curator.record_turn(CTX, "问", "答") is None
    assert curator.short_term.total(CTX.session_id) == 0
    assert curator.history(CTX) == []


def test_tenth_turn_writes_long_term() -> None:
    long = FakeLongTermStore()
    curator = _curator(long=long)
    _fill(curator, 10)
    assert long.has_batch(CTX, 10)
    assert any(item.mem_key == "fact.demo" for item in long.active)


def test_restart_catch_up_induces_missing_batch() -> None:
    store = FakeShortStore()
    for index in range(1, 11):
        store.append(
            CTX,
            Turn(human=f"问{index}", ai=f"答{index}", index=index),
        )
    long = FakeLongTermStore()
    curator = _curator(short=store, long=long)
    assert curator.history(CTX)[-1].index == 10
    assert long.has_batch(CTX, 10)
    assert any(item.mem_key == "fact.demo" for item in long.active)


def test_null_store_still_keeps_process_window() -> None:
    curator = MemoryCurator(
        _settings(),
        NullLongTermStore(),
        JsonModel(),
        short_term=ShortTermMemory(10),
        short_store=None,
    )
    stored = curator.record_turn(CTX, "问", "答")
    assert stored is not None
    assert curator.history(CTX)[0].human == "问"


def _key(ctx: RunContext) -> tuple[str, str, str]:
    return (ctx.tenant_id, ctx.store_id, ctx.session_id)
