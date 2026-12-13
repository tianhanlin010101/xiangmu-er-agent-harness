"""问题集覆盖：每个可回答问题的关键词至少落在一个切片里。"""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from agent_app.knowledge.chunker import chunk_document
from agent_app.knowledge.parser import parse_file
from agent_app.knowledge.rule_store import default_rule

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "knowledge" / "refund-policy.md"
QUESTIONS = ROOT / "tests" / "fixtures" / "kb_questions.json"


def test_answerable_keywords_appear_in_some_chunk() -> None:
    parsed = parse_file(DOC, heading_levels=[2, 3])
    drafts = chunk_document(parsed, default_rule(uuid4()))
    bodies = [item.content for item in drafts]
    data = json.loads(QUESTIONS.read_text(encoding="utf-8"))
    missing: list[str] = []
    for question in data["questions"]:
        if not question["answerable"]:
            continue
        absent = [
            keyword
            for keyword in question["expected_keywords"]
            if not any(keyword in body for body in bodies)
        ]
        if absent:
            missing.append(
                f"{question['id']} 缺 {absent}；切片 {len(drafts)} 块，"
                f"标题={[item.heading for item in drafts]}"
            )
    assert not missing, "问题集关键词未被切进切片：\n" + "\n".join(missing)
