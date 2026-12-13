from uuid import uuid4

import pytest

from agent_app.knowledge.exceptions import RuleInvalid
from agent_app.knowledge.models import ChunkRule, DEFAULT_SEPARATORS
from agent_app.knowledge.rule_store import InMemoryRuleStore, default_rule
from agent_app.knowledge.validation import validate_rule


def _rule(**changes) -> ChunkRule:
    values = dict(
        rule_id=uuid4(),
        knowledge_base_id=uuid4(),
        separators=list(DEFAULT_SEPARATORS),
        heading_levels=[2, 3],
    )
    values.update(changes)
    return ChunkRule(**values)


def test_min_chunk_below_50_rejected() -> None:
    with pytest.raises(RuleInvalid, match="最小块不能小于 50"):
        validate_rule(_rule(min_chunk_size=49, chunk_size=200, max_chunk_size=400, chunk_overlap=20))


def test_max_chunk_above_4000_rejected() -> None:
    with pytest.raises(RuleInvalid, match="最大块不能超过 4000"):
        validate_rule(_rule(max_chunk_size=4001, chunk_size=500, chunk_overlap=60, min_chunk_size=100))


def test_chunk_size_business_range_rejected() -> None:
    with pytest.raises(RuleInvalid, match="100 到 2000"):
        validate_rule(_rule(chunk_size=80, min_chunk_size=50, max_chunk_size=400, chunk_overlap=10))


def test_min_greater_than_target_rejected() -> None:
    with pytest.raises(RuleInvalid, match="不能大于目标大小"):
        validate_rule(_rule(min_chunk_size=400, chunk_size=300, max_chunk_size=800, chunk_overlap=20))


def test_target_greater_than_max_rejected() -> None:
    with pytest.raises(RuleInvalid, match="不能大于最大块"):
        validate_rule(_rule(chunk_size=1200, max_chunk_size=1000, min_chunk_size=100, chunk_overlap=60))


def test_overlap_equal_target_rejected() -> None:
    with pytest.raises(RuleInvalid, match="必须小于目标大小"):
        validate_rule(_rule(chunk_size=200, chunk_overlap=200, min_chunk_size=50, max_chunk_size=400))


def test_overlap_ratio_over_half_rejected() -> None:
    with pytest.raises(RuleInvalid, match="超过上限"):
        validate_rule(
            _rule(
                chunk_size=200,
                chunk_overlap=110,
                min_chunk_size=50,
                max_chunk_size=400,
                max_overlap_ratio=0.5,
            )
        )


def test_budget_below_min_rejected() -> None:
    with pytest.raises(RuleInvalid, match="小于最小块"):
        validate_rule(
            _rule(chunk_size=200, chunk_overlap=90, min_chunk_size=120, max_chunk_size=400)
        )


def test_empty_separators_rejected() -> None:
    with pytest.raises(RuleInvalid, match="分隔符不能为空"):
        validate_rule(_rule(separators=[]))


def test_separators_must_end_with_empty_string() -> None:
    with pytest.raises(RuleInvalid, match="最后一项必须是空字符串"):
        validate_rule(_rule(separators=["\n\n", "。"]))


def test_separators_reject_non_string() -> None:
    with pytest.raises(RuleInvalid, match="必须都是字符串"):
        validate_rule(_rule(separators=["\n\n", 1, ""]))  # type: ignore[list-item]


def test_empty_heading_levels_rejected() -> None:
    with pytest.raises(RuleInvalid, match="标题层级不能为空"):
        validate_rule(_rule(heading_levels=[]))


def test_heading_level_out_of_range_rejected() -> None:
    with pytest.raises(RuleInvalid, match="标题层级"):
        validate_rule(_rule(heading_levels=[0, 3]))
    with pytest.raises(RuleInvalid, match="标题层级"):
        validate_rule(_rule(heading_levels=[2, 7]))


def test_second_rule_for_same_kb_rejected() -> None:
    store = InMemoryRuleStore()
    kb = uuid4()
    store.insert(default_rule(kb))
    with pytest.raises(RuleInvalid, match="只能有一条规则"):
        store.insert(default_rule(kb))


def test_update_current_keeps_same_rule_id_and_sets_custom() -> None:
    store = InMemoryRuleStore()
    kb = uuid4()
    first = store.insert(default_rule(kb))
    assert first.mode == "default"
    second = store.update_current(kb, chunk_size=600)
    assert second.rule_id == first.rule_id
    assert second.chunk_size == 600
    assert second.mode == "custom"
    assert store.current(kb).rule_id == first.rule_id
    assert len(store.rules) == 1


def test_default_rule_matches_template() -> None:
    rule = default_rule(uuid4())
    validate_rule(rule)
    assert rule.mode == "default"
    assert rule.chunk_size == 500
    assert rule.min_chunk_size == 100
    assert rule.max_chunk_size == 1000
    assert rule.chunk_overlap == 60
    assert rule.separators == list(DEFAULT_SEPARATORS)
    assert rule.table_policy == "keep"
    assert rule.code_block_policy == "keep"
