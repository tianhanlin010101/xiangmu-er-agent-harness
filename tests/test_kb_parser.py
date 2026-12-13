from pathlib import Path

import pytest

from agent_app.knowledge.exceptions import ParseError
from agent_app.knowledge.parser import parse_markdown

ROOT = Path(__file__).resolve().parents[1]
REFUND = (ROOT / "knowledge" / "refund-policy.md").read_text(encoding="utf-8")


def test_missing_title_without_h1_rejected() -> None:
    text = "---\nowner: x\n---\n\n只有正文没有标题。\n"
    with pytest.raises(ParseError, match="缺少标题"):
        parse_markdown(text, source_uri="x.md", heading_levels=[2, 3])


def test_title_falls_back_to_h1() -> None:
    text = "---\nowner: x\n---\n\n# 从标题来\n\n正文。\n"
    parsed = parse_markdown(text, source_uri="x.md", heading_levels=[2, 3])
    assert parsed.title == "从标题来"
    assert parsed.doc_id == ""
    assert parsed.version == ""


def test_bad_date_is_rejected() -> None:
    text = "---\ntitle: t\neffective_from: 不是日期\n---\n\n# t\n\n正文。\n"
    with pytest.raises(ParseError, match="日期无法解析"):
        parse_markdown(text, source_uri="bad-date.md", heading_levels=[2, 3])


def test_h1_is_not_a_section() -> None:
    parsed = parse_markdown(REFUND, source_uri="refund-policy.md", heading_levels=[2, 3])
    headings = [item.heading for item in parsed.sections]
    assert "退款政策" not in headings
    assert parsed.title == "退款政策"
    assert any(item.preamble for item in parsed.sections)


def test_h2_h3_split() -> None:
    parsed = parse_markdown(REFUND, source_uri="refund-policy.md", heading_levels=[2, 3])
    headings = [item.heading for item in parsed.sections if not item.preamble]
    assert "1. 适用范围" in headings
    assert "2.1 七天无理由退货" in headings
    two_one = next(item for item in parsed.sections if item.heading.startswith("2.1"))
    assert two_one.heading_path[0].startswith("2.")
    assert two_one.heading_path[-1].startswith("2.1")


def test_hash_in_code_is_not_heading() -> None:
    text = """---
title: 代码
doc_id: code
version: "1"
---

# 代码

## 示例

```python
# 这不是标题
print(1)
```
"""
    parsed = parse_markdown(text, source_uri="c.md", heading_levels=[2, 3])
    headings = [item.heading for item in parsed.sections]
    assert "这不是标题" not in headings
    assert any(block.kind == "code" for section in parsed.sections for block in section.blocks)


def test_table_requires_separator() -> None:
    text = """---
title: 表
doc_id: t
version: "1"
---

# 表

## 一

| 不是表格
只是竖线开头
"""
    parsed = parse_markdown(text, source_uri="t.md", heading_levels=[2])
    kinds = [block.kind for section in parsed.sections for block in section.blocks]
    assert "table" not in kinds


def test_unclosed_code_raises() -> None:
    text = """---
title: 坏
doc_id: bad
version: "1"
---

# 坏

## 一

```python
print(1)
"""
    with pytest.raises(ParseError, match="没有闭合"):
        parse_markdown(text, source_uri="bad.md", heading_levels=[2])


def test_frontmatter_tenant_store_extracted() -> None:
    parsed = parse_markdown(REFUND, source_uri="refund-policy.md", heading_levels=[2, 3])
    assert parsed.tenant_id == "demo"
    assert parsed.store_id == "store-1"


def test_clean_does_not_rewrite_body() -> None:
    parsed = parse_markdown(REFUND, source_uri="refund-policy.md", heading_levels=[2, 3])
    assert "不代表真实业务承诺" in parsed.cleaned
    assert "例外与特殊场景" in parsed.cleaned
    assert "\r" not in parsed.cleaned
