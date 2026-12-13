"""第 0 步校验：文档、frontmatter 和问题集必须互相自洽。

这些测试不连数据库、不调模型，只检查：
- 文档存在且 frontmatter 完整；
- 问题集数量够用，且 id 不重复；
- 每个可回答问题都能在文档中找到对应章节和关键词；
- 每个不可回答问题都没有编造章节。

以后改文档或改问题集，先跑这组测试。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DOC_PATH = ROOT / "knowledge" / "refund-policy.md"
QUESTIONS_PATH = ROOT / "tests" / "fixtures" / "kb_questions.json"
HEADING = re.compile(r"^(#{2,3})\s+(.+)$")


def _split_frontmatter(text: str) -> tuple[dict, str]:
    """把 --- 包起来的 frontmatter 和正文分开。"""
    assert text.startswith("---"), "文档必须以 frontmatter 开头"
    parts = text.split("---", 2)
    assert len(parts) == 3, "frontmatter 必须用 --- 包起来"
    return yaml.safe_load(parts[1]) or {}, parts[2]


def _sections(body: str) -> dict[str, str]:
    """按 ## / ### 标题切段，返回「标题 -> 该节正文」。"""
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        matched = HEADING.match(line)
        if matched:
            current = matched.group(2).strip()
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    return {title: "\n".join(lines).strip() for title, lines in sections.items()}


def _load():
    text = DOC_PATH.read_text(encoding="utf-8")
    front, body = _split_frontmatter(text)
    data = json.loads(QUESTIONS_PATH.read_text(encoding="utf-8"))
    return front, body, data


def test_document_and_questions_exist() -> None:
    assert DOC_PATH.is_file()
    assert QUESTIONS_PATH.is_file()


def test_frontmatter_has_required_fields() -> None:
    front, _, _ = _load()
    for key in ("title", "doc_id", "scope", "version", "effective_from"):
        assert front.get(key), f"frontmatter 缺少 {key}"


def test_question_set_has_enough_cases() -> None:
    _, _, data = _load()
    questions = data["questions"]
    assert len(questions) >= 12
    assert sum(1 for q in questions if q["answerable"]) >= 8
    assert sum(1 for q in questions if not q["answerable"]) >= 3


def test_question_ids_are_unique() -> None:
    _, _, data = _load()
    ids = [q["id"] for q in data["questions"]]
    assert len(ids) == len(set(ids))


def test_answerable_questions_reference_real_sections() -> None:
    _, body, data = _load()
    sections = _sections(body)
    for question in data["questions"]:
        if not question["answerable"]:
            continue
        section = question["expected_section"]
        assert section in sections, f"{question['id']} 的章节不存在: {section}"
        assert question["expected_answer"], f"{question['id']} 缺少 expected_answer"
        assert question["expected_keywords"], f"{question['id']} 缺少 expected_keywords"


def test_expected_keywords_exist_in_the_document_section() -> None:
    _, body, data = _load()
    sections = _sections(body)
    for question in data["questions"]:
        if not question["answerable"]:
            continue
        text = sections[question["expected_section"]]
        for keyword in question["expected_keywords"]:
            assert keyword in text, (
                f"{question['id']} 的关键词 {keyword!r} "
                f"不在章节 {question['expected_section']!r} 中"
            )


def test_unanswerable_questions_have_no_section_or_keywords() -> None:
    _, _, data = _load()
    for question in data["questions"]:
        if question["answerable"]:
            continue
        assert question["expected_section"] is None
        assert question["expected_answer"] is None
        assert question["expected_keywords"] == []


def test_expected_doc_matches_frontmatter() -> None:
    front, _, data = _load()
    for question in data["questions"]:
        assert question["expected_doc"] == front["doc_id"]
