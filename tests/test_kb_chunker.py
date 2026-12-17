from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.knowledge.chunker import (
    chunk_document,
    overlap_suffix,
    pack_text_pieces,
    paragraph_separators,
    sentence_separators,
    split_sentences,
)
from agent_app.knowledge.exceptions import OversizeBlockError
from agent_app.knowledge.models import DEFAULT_SEPARATORS, ChunkRule
from agent_app.knowledge.parser import parse_markdown
from agent_app.knowledge.rule_store import default_rule
from agent_app.knowledge.validation import content_sha256

ROOT = Path(__file__).resolve().parents[1]
REFUND = (ROOT / "knowledge" / "refund-policy.md").read_text(encoding="utf-8")
LONG = (ROOT / "tests" / "fixtures" / "long_policy.md").read_text(encoding="utf-8")


def _rule(**changes) -> ChunkRule:
    values = dict(
        rule_id=uuid4(),
        knowledge_base_id=uuid4(),
        separators=list(DEFAULT_SEPARATORS),
        heading_levels=[2, 3],
    )
    values.update(changes)
    return ChunkRule(**values)


def _parse(text: str, source: str = "doc.md"):
    return parse_markdown(text, source_uri=source, heading_levels=[2, 3])


def _md(body: str) -> str:
    return (
        "---\ntitle: 样例\ndoc_id: sample\nversion: \"1\"\n---\n\n# 样例\n\n" + body
    )


def test_short_section_kept_and_marked() -> None:
    text = _md("## 短节\n\n本节用于验证短块保留策略，长度大约四十字整，切完以后仍然整段保留。\n")
    drafts = chunk_document(_parse(text), _rule())
    shorts = [item for item in drafts if item.heading == "短节"]
    assert len(shorts) == 1
    assert shorts[0].metadata.get("short") is True
    assert "仍然整段保留" in shorts[0].content
    assert len(shorts[0].content) < 100


def test_long_section_splits_and_stays_within_max() -> None:
    parsed = _parse(LONG, "long_policy.md")
    drafts = chunk_document(parsed, _rule())
    long_chunks = [item for item in drafts if item.heading.startswith("1.")]
    assert len(long_chunks) >= 2
    assert all(len(item.content) <= 1000 for item in drafts)
    assert all(len(item.content) <= 500 or item.metadata.get("table") or item.metadata.get("code_block") for item in drafts)


def test_overlap_only_within_same_section() -> None:
    parsed = _parse(LONG, "long_policy.md")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=1000, chunk_overlap=40)
    drafts = chunk_document(parsed, rule)
    long_chunks = [
        item
        for item in drafts
        if item.heading.startswith("1.")
        and not item.metadata.get("table")
        and not item.metadata.get("code_block")
    ]
    assert len(long_chunks) >= 2
    overlapped = False
    for prev, cur in zip(long_chunks, long_chunks[1:]):
        assert len(cur.content) <= rule.chunk_size
        expected = overlap_suffix(prev.content, rule.chunk_overlap)
        if expected and cur.content.startswith(expected):
            overlapped = True
            continue
        if expected and len(expected) + len(cur.content) - len(expected) > rule.chunk_size:
            assert len(cur.content) <= rule.chunk_size
            continue
        prefix = cur.content[: min(len(expected), len(cur.content))]
        assert prev.content.endswith(prefix) or len(cur.content) == rule.chunk_size
        overlapped = overlapped or bool(prefix)
    assert overlapped


def test_no_overlap_across_headings() -> None:
    parsed = _parse(LONG, "long_policy.md")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=1000, chunk_overlap=40)
    drafts = chunk_document(parsed, rule)
    long_chunks = [item for item in drafts if item.heading.startswith("1.")]
    short_chunks = [item for item in drafts if item.heading.startswith("2.")]
    assert long_chunks and short_chunks
    tail = long_chunks[-1].content[-rule.chunk_overlap :]
    assert not short_chunks[0].content.startswith(tail)


def test_table_kept_whole() -> None:
    parsed = _parse(REFUND, "refund-policy.md")
    drafts = chunk_document(parsed, default_rule(uuid4()))
    tables = [item for item in drafts if item.metadata.get("table") and "支付方式" in item.content]
    assert len(tables) == 1
    assert "微信支付" in tables[0].content
    assert "即时到账" in tables[0].content
    assert tables[0].content.count("| 微信支付") == 1


def test_oversized_table_splits_with_repeated_header() -> None:
    header = "| " + " | ".join(f"列{i}" for i in range(6)) + " |"
    sep = "|" + "|".join(["---"] * 6) + "|"
    rows = [f"| {'数据'*8}{i} |" + " | ".join(["甲" * 8] * 5) + " |" for i in range(12)]
    text = _md("## 大表\n\n" + "\n".join([header, sep, *rows]) + "\n")
    rule = _rule(
        chunk_size=220,
        min_chunk_size=50,
        max_chunk_size=280,
        chunk_overlap=20,
        table_policy="split_rows",
    )
    drafts = chunk_document(_parse(text), rule)
    tables = [item for item in drafts if item.metadata.get("table")]
    assert len(tables) >= 2
    for item in tables:
        assert item.content.startswith(header)
        assert sep in item.content.splitlines()[1]


def test_code_block_kept_whole() -> None:
    parsed = _parse(LONG, "long_policy.md")
    drafts = chunk_document(parsed, _rule())
    codes = [item for item in drafts if item.metadata.get("code_block")]
    assert len(codes) == 1
    assert codes[0].content.startswith("```python")
    assert codes[0].content.rstrip().endswith("```")
    assert "def refund_window" in codes[0].content


def test_oversized_code_splits_keep_fences() -> None:
    inner = "\n".join(f"value_{i} = '{ 'x' * 40 }'" for i in range(20))
    text = _md("## 代码\n\n```python\n" + inner + "\n```\n")
    rule = _rule(
        chunk_size=180,
        min_chunk_size=50,
        max_chunk_size=220,
        chunk_overlap=20,
        code_block_policy="split",
    )
    drafts = chunk_document(_parse(text), rule)
    codes = [item for item in drafts if item.metadata.get("code_block")]
    assert len(codes) >= 2
    for item in codes:
        assert item.content.startswith("```")
        assert item.content.rstrip().endswith("```")


def test_heading_path_and_non_empty_body() -> None:
    parsed = _parse(REFUND, "refund-policy.md")
    drafts = chunk_document(parsed, default_rule(uuid4()))
    two_one = [item for item in drafts if item.heading.startswith("2.1")]
    assert two_one
    assert two_one[0].heading_path[0].startswith("2.")
    assert two_one[0].heading_path[-1].startswith("2.1")
    for item in drafts:
        assert item.content.strip()
        if not item.metadata.get("preamble"):
            assert item.heading.strip()


def test_content_hash_matches_body() -> None:
    parsed = _parse(REFUND, "refund-policy.md")
    drafts = chunk_document(parsed, default_rule(uuid4()))
    assert drafts
    for item in drafts:
        assert item.metadata["content_hash"] == content_sha256(item.content)


def test_refund_policy_chunk_count_in_range() -> None:
    parsed = _parse(REFUND, "refund-policy.md")
    drafts = chunk_document(parsed, default_rule(uuid4()))
    assert 8 <= len(drafts) <= 12, [item.heading for item in drafts]
    for index, item in enumerate(drafts, start=1):
        assert index >= 1
        n = len(item.content)
        assert n <= 1000
        if not item.metadata.get("table") and not item.metadata.get("code_block"):
            assert n <= 500
            if n < 100:
                assert item.metadata.get("short") is True


def test_short_plus_long_stays_within_chunk_size() -> None:
    short = "甲" * 90
    long = "乙" * 440
    text = _md(f"## 合并\n\n{short}\n\n{long}\n")
    drafts = chunk_document(_parse(text), _rule())
    assert drafts
    for item in drafts:
        if item.metadata.get("table") or item.metadata.get("code_block"):
            continue
        assert len(item.content) <= 500
    leftover = [item for item in drafts if "甲" in item.content and "乙" not in item.content]
    if leftover:
        assert leftover[0].metadata.get("short") is True


def test_protected_block_not_merged_with_text() -> None:
    short = "甲" * 40
    table = "| A | B |\n|---|---|\n| 1 | 2 |"
    text = _md(f"## 混排\n\n{short}\n\n{table}\n")
    drafts = chunk_document(_parse(text), _rule())
    tables = [item for item in drafts if item.metadata.get("table")]
    texts = [item for item in drafts if not item.metadata.get("table")]
    assert tables and texts
    assert "甲" not in tables[0].content
    assert texts[0].metadata.get("short") is True


def test_protected_table_may_exceed_target_but_not_max() -> None:
    cell = "数据说明" * 8
    rows = [f"| {cell} | {cell} | {cell} |" for _ in range(6)]
    table = "\n".join(["| A | B | C |", "|---|---|---|", *rows])
    assert 500 < len(table) <= 1000
    text = _md(f"## 中表\n\n{table}\n")
    drafts = chunk_document(_parse(text), _rule())
    tables = [item for item in drafts if item.metadata.get("table")]
    assert len(tables) == 1
    assert 500 < len(tables[0].content) <= 1000


def test_keep_oversize_table_fails() -> None:
    row = "| " + ("宽单元格" * 80) + " | x |"
    table = "\n".join(["| A | B |", "|---|---|", row, row, row])
    assert len(table) > 1000
    text = _md(f"## 超长表\n\n{table}\n")
    with pytest.raises(OversizeBlockError, match="超过最大块") as caught:
        chunk_document(_parse(text, "knowledge/policy.md"), _rule(table_policy="keep"))
    assert caught.value.block_kind == "table"
    assert "knowledge/policy.md" in str(caught.value)
    assert "超长表" in str(caught.value)


def test_split_rows_oversize_atom_fails() -> None:
    header = "| A | B |"
    sep = "|---|---|"
    huge = "| " + ("字" * 1100) + " | 尾 |"
    table = "\n".join([header, sep, huge])
    text = _md(f"## 单行超长\n\n{table}\n")
    with pytest.raises(OversizeBlockError, match="某一行加表头"):
        chunk_document(
            _parse(text, "wide.md"),
            _rule(table_policy="split_rows", max_chunk_size=1000),
        )


def test_split_rows_repeats_header_without_truncation() -> None:
    header = "| 列一 | 列二 |"
    sep = "|---|---|"
    rows = [f"| 行{i}内容内容 | 值{i} |" for i in range(40)]
    table = "\n".join([header, sep, *rows])
    text = _md(f"## 大表\n\n{table}\n")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=400, chunk_overlap=20, table_policy="split_rows")
    drafts = chunk_document(_parse(text), rule)
    tables = [item for item in drafts if item.metadata.get("table")]
    assert len(tables) >= 2
    original = table
    for item in tables:
        assert item.content.startswith(header)
        assert len(item.content) <= 400
        assert item.content in original or all(
            line in original for line in item.content.splitlines() if not line.startswith("|---")
        )


def test_keep_oversize_code_fails() -> None:
    inner = "\n".join(f"value_{i} = '{ 'x' * 40 }'" for i in range(30))
    text = _md("## 代码\n\n```python\n" + inner + "\n```\n")
    with pytest.raises(OversizeBlockError, match="代码"):
        chunk_document(_parse(text, "code.md"), _rule(code_block_policy="keep"))


def test_split_code_long_line_fails() -> None:
    text = _md("## 代码\n\n```python\n" + ("x" * 1100) + "\n```\n")
    with pytest.raises(OversizeBlockError, match="某一行加围栏"):
        chunk_document(
            _parse(text, "code.md"),
            _rule(code_block_policy="split", max_chunk_size=1000),
        )


def test_split_sentences_keeps_punct_and_closers() -> None:
    parts = split_sentences("第一句。第二句！第三句？第四句；")
    assert parts == ["第一句。", "第二句！", "第三句？", "第四句；"]
    assert split_sentences("没有标点的一整段") == ["没有标点的一整段"]
    assert split_sentences("什么？！接着说。") == ["什么？！", "接着说。"]
    assert split_sentences('他说：“可以退货。”下句。') == ['他说：“可以退货。”', "下句。"]
    assert split_sentences("见《办法》。下一句。") == ["见《办法》。", "下一句。"]


def test_greedy_merge_fills_budget_not_one_sentence_each() -> None:
    sentences = [f"这是第{i}条说明，内容用来填满预算。" for i in range(12)]
    text = _md("## 合并句\n\n" + "".join(sentences) + "\n")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=400, chunk_overlap=40)
    drafts = chunk_document(_parse(text), rule)
    bodies = [item for item in drafts if item.heading == "合并句"]
    assert len(bodies) >= 2
    assert len(bodies) < len(sentences)
    for item in bodies:
        assert len(item.content) <= 200
        if not item.metadata.get("hard_split"):
            assert item.content.count("。") >= 2 or item.metadata.get("short")


def test_long_sentence_hard_splits_and_keeps_all_chars() -> None:
    sentence = "字" * 500 + "。"
    text = _md("## 长句\n\n" + sentence + "\n")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=400, chunk_overlap=40)
    drafts = chunk_document(_parse(text), rule)
    parts = [item for item in drafts if item.heading == "长句"]
    assert len(parts) >= 3
    assert all(item.metadata.get("hard_split") for item in parts)
    assert all(len(item.content) <= 200 for item in parts)
    assert "字" * 80 in parts[0].content
    assert "。" in parts[-1].content
    assert sum(len(item.content) for item in parts) >= 501


def test_hard_split_not_merged_with_next_sentence() -> None:
    from agent_app.knowledge.chunker import _Piece

    long = "甲" * 120
    pieces = [_Piece(text=long), _Piece(text="下一句。")]
    packed = pack_text_pieces(pieces, budget=100)
    hards = [item for item in packed if item.hard_split]
    normals = [item for item in packed if not item.hard_split]
    assert hards
    assert any(item.text == "下一句。" for item in normals)
    assert all("下一句" not in item.text for item in hards)


def test_overlap_prefers_sentence_start() -> None:
    prev = "开头说明。" + "中间一句。" + "最后一句。"
    suffix = overlap_suffix(prev, 8)
    assert suffix == "最后一句。"


def test_overlap_recomputes_short() -> None:
    first = "这是一句完整的政策说明。" * 15
    second = "短。"
    text = _md(f"## 重叠短\n\n{first}{second}\n")
    rule = _rule(chunk_size=200, min_chunk_size=50, max_chunk_size=400, chunk_overlap=40)
    drafts = chunk_document(_parse(text), rule)
    bodies = [item for item in drafts if item.heading == "重叠短"]
    assert len(bodies) >= 2
    last = bodies[-1]
    if len(last.content) >= 50:
        assert last.metadata.get("short") is None
    else:
        assert last.metadata.get("short") is True


def test_custom_separators_skip_semicolon() -> None:
    text = _md("## 分号\n\n甲项；乙项；丙项。下一句。\n")
    default = chunk_document(_parse(text), _rule())
    custom = chunk_document(
        _parse(text),
        _rule(separators=["\n\n", "\n", "。", "！", "？", ""]),
    )
    custom_body = next(item.content for item in custom if item.heading == "分号")
    assert "甲项；" in "".join(item.content for item in default)
    assert custom_body.count("；") >= 2
    assert "甲项；乙项；丙项。" in custom_body


def test_custom_separator_splits_on_new_mark() -> None:
    text = _md("## 标记\n\n前半@@后半。结尾。\n")
    drafts = chunk_document(
        _parse(text),
        _rule(
            chunk_size=120,
            min_chunk_size=50,
            max_chunk_size=400,
            chunk_overlap=20,
            separators=["\n\n", "\n", "。", "@@", ""],
        ),
    )
    body = "".join(item.content for item in drafts if item.heading == "标记")
    assert "@@" in body
    parts = split_sentences("前半@@后半。", ["。", "@@"])
    assert parts[0].endswith("@@")


def test_keep_separator_false_drops_blank_lines() -> None:
    text = _md("## 换行\n\n第一段内容足够长。\n\n第二段内容也足够长。\n")
    kept = chunk_document(_parse(text), _rule(keep_separator=True))
    dropped = chunk_document(_parse(text), _rule(keep_separator=False))
    kept_body = next(item.content for item in kept if item.heading == "换行")
    dropped_body = next(item.content for item in dropped if item.heading == "换行")
    assert "\n\n" in kept_body
    assert "\n\n" not in dropped_body
    assert "。" in dropped_body


def test_paragraph_and_sentence_separator_helpers() -> None:
    assert paragraph_separators(["@@", "\n\n", "。", ""]) == ["@@", "\n\n"]
    assert paragraph_separators(["\n\n", "\n", "。", ""]) == ["\n\n", "\n"]
    assert paragraph_separators(["\n", "\n\n", "。", ""]) == ["\n", "\n\n"]
    assert paragraph_separators(list(DEFAULT_SEPARATORS)) == ["\n\n", "\n"]
    assert sentence_separators(["@@", "\n\n", "。", ""]) == ["。"]
    assert sentence_separators(["\n\n", "\n", "。", "@@", ""]) == ["。", "@@"]
    assert sentence_separators(list(DEFAULT_SEPARATORS)) == ["。", "！", "？", "；"]
    assert "@@" not in sentence_separators(["@@", "\n\n", "。", ""])
    assert paragraph_separators(["@@", "@@", "。", ""]) == ["@@"]
    assert sentence_separators(["@@", "@@", "。", ""]) == ["。"]
    assert paragraph_separators(["。", ""]) == ["。"]
    assert sentence_separators(["。", ""]) == []
    assert paragraph_separators([""]) == []
    assert sentence_separators([""]) == []


def test_custom_paragraph_separator_at_sign() -> None:
    text = _md("## 段标\n\n甲@@乙。\n")
    seps = ["@@", "\n\n", "。", ""]
    kept = chunk_document(_parse(text), _rule(separators=seps, keep_separator=True))
    dropped = chunk_document(_parse(text), _rule(separators=seps, keep_separator=False))
    kept_body = "".join(item.content for item in kept if item.heading == "段标")
    dropped_body = "".join(item.content for item in dropped if item.heading == "段标")
    assert "@@" in kept_body
    assert "@@" not in dropped_body
    assert "甲" in dropped_body and "乙。" in dropped_body
    assert paragraph_separators(seps) == ["@@", "\n\n"]
    assert sentence_separators(seps) == ["。"]


def test_custom_paragraph_separator_pipes() -> None:
    text = _md("## 管道\n\n左||右。\n")
    seps = ["||", "\n\n", "。", ""]
    kept = chunk_document(_parse(text), _rule(separators=seps, keep_separator=True))
    dropped = chunk_document(_parse(text), _rule(separators=seps, keep_separator=False))
    kept_body = "".join(item.content for item in kept if item.heading == "管道")
    dropped_body = "".join(item.content for item in dropped if item.heading == "管道")
    assert "||" in kept_body
    assert "||" not in dropped_body
    assert "左" in dropped_body and "右。" in dropped_body

