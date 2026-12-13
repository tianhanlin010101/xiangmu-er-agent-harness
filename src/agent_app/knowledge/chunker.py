"""按规则把解析结果切成切片草稿。文字：段落 → 句子 → 贪心合并 → 硬切。"""

from __future__ import annotations

from dataclasses import dataclass

from agent_app.knowledge.exceptions import ChunkError, OversizeBlockError, RuleInvalid
from agent_app.knowledge.models import ChunkDraft, ChunkRule
from agent_app.knowledge.parser import Block, ParsedDocument, Section
from agent_app.knowledge.validation import content_sha256, validate_chunks, validate_rule

CLOSERS = "\"'”’）)】》〉」』"
DEFAULT_SENTENCE_SEPS = ["。", "！", "？", "；"]


@dataclass
class _Piece:
    text: str
    hard_split: bool = False
    gap: str = ""


def chunk_document(parsed: ParsedDocument, rule: ChunkRule) -> list[ChunkDraft]:
    validate_rule(rule)
    drafts: list[ChunkDraft] = []
    for section in parsed.sections:
        drafts.extend(_chunk_section(section, rule, parsed.source_uri))
    for draft in drafts:
        if rule.trim_whitespace:
            draft.content = draft.content.strip()
        draft.metadata = {
            **draft.metadata,
            "content_hash": content_sha256(draft.content),
            "source_start_line": draft.source_start_line,
            "source_end_line": draft.source_end_line,
            "section_level": draft.metadata.get("section_level"),
        }
        draft.metadata = {key: value for key, value in draft.metadata.items() if value is not None}
    validate_chunks(drafts, rule, source_uri=parsed.source_uri)
    if any(not d.content for d in drafts):
        raise ChunkError("存在空切片。请检查文档或规则。")
    return drafts


def _chunk_section(section: Section, rule: ChunkRule, source_uri: str) -> list[ChunkDraft]:
    raw: list[ChunkDraft] = []
    for block in section.blocks:
        if block.kind == "text":
            raw.extend(_split_text_block(block, section, rule))
        elif block.kind == "table":
            raw.extend(_split_table_block(block, section, rule, source_uri))
        else:
            raw.extend(_split_code_block(block, section, rule, source_uri))
    raw = [item for item in raw if item.content.strip()]
    raw = _merge_short(raw, rule)
    raw = _apply_overlap(raw, rule)
    for item in raw:
        item.metadata.setdefault("preamble", section.preamble)
        if section.level is not None:
            item.metadata.setdefault("section_level", section.level)
        if len(item.content) >= rule.min_chunk_size:
            item.metadata.pop("short", None)
        elif len(item.content) < rule.min_chunk_size:
            item.metadata["short"] = True
    return raw


def _base_meta(section: Section, block: Block, extra: dict | None = None) -> dict:
    meta = {
        "preamble": section.preamble,
        "section_level": section.level,
        "source_start_line": block.start_line,
        "source_end_line": block.end_line,
    }
    if extra:
        meta.update(extra)
    return meta


def _draft(section: Section, content: str, block: Block, extra: dict | None = None) -> ChunkDraft:
    return ChunkDraft(
        heading=section.heading,
        heading_path=list(section.heading_path),
        content=content,
        metadata=_base_meta(section, block, extra),
        source_start_line=block.start_line,
        source_end_line=block.end_line,
    )


def body_budget(rule: ChunkRule) -> int:
    budget = rule.chunk_size - rule.chunk_overlap
    if budget < 1:
        raise RuleInvalid("切块正文预算小于 1。请调小 overlap 或调大 chunk_size。")
    return budget


def _nonempty_before_hardcut(separators: list[str]) -> list[str]:
    body = separators[:-1] if separators else []
    return [item for item in body if item]


def paragraph_separators(separators: list[str]) -> list[str]:
    """前两个非空项是段落分隔符，去重后保留首次出现顺序。"""
    first_two = _nonempty_before_hardcut(separators)[:2]
    seen: list[str] = []
    for item in first_two:
        if item not in seen:
            seen.append(item)
    return seen


def sentence_separators(separators: list[str]) -> list[str]:
    """跳过前两个非空项，剩余非空项是句子分隔符。"""
    return _nonempty_before_hardcut(separators)[2:]


def _split_text_block(block: Block, section: Section, rule: ChunkRule) -> list[ChunkDraft]:
    budget = body_budget(rule)
    pieces = split_text_units(block.content, budget, rule)
    packed = pack_text_pieces(pieces, budget)
    out: list[ChunkDraft] = []
    for piece in packed:
        extra: dict = {}
        if piece.hard_split:
            extra["hard_split"] = True
        if len(piece.text) < rule.min_chunk_size:
            extra["short"] = True
        out.append(_draft(section, piece.text, block, extra))
    return out


def split_text_units(text: str, budget: int, rule: ChunkRule) -> list[_Piece]:
    """按规则里的段落分隔符切段，再按句子分隔符切句。"""
    if not text.strip():
        return []
    keep = rule.keep_separator
    fragments = [("", text)]
    for sep in paragraph_separators(rule.separators):
        nxt: list[tuple[str, str]] = []
        for gap, part in fragments:
            pieces = part.split(sep)
            for index, piece in enumerate(pieces):
                piece_gap = gap if index == 0 else (sep if keep else "")
                nxt.append((piece_gap, piece))
        fragments = nxt
    units: list[_Piece] = []
    sent_seps = sentence_separators(rule.separators)
    for gap, fragment in fragments:
        if not fragment.strip():
            continue
        sentences = split_sentences(fragment, sent_seps)
        if not sentences and len(fragment) > budget:
            sentences = [fragment]
        for s_index, sentence in enumerate(sentences):
            units.append(_Piece(text=sentence, gap=gap if s_index == 0 else ""))
    return units


def split_sentences(text: str, separators: list[str] | None = None) -> list[str]:
    """按规则句子分隔符切句。连续分隔符算一个边界，后接右引号/括号跟前一句。"""
    if not text:
        return []
    seps = [item for item in (separators if separators is not None else DEFAULT_SENTENCE_SEPS) if item]
    if not seps:
        return [text]
    ordered = sorted(seps, key=len, reverse=True)
    sentences: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        matched = next((sep for sep in ordered if text.startswith(sep, i)), None)
        if matched:
            buf.append(matched)
            i += len(matched)
            while True:
                again = next((sep for sep in ordered if text.startswith(sep, i)), None)
                if not again:
                    break
                buf.append(again)
                i += len(again)
            while i < n and text[i] in CLOSERS:
                buf.append(text[i])
                i += 1
            sentences.append("".join(buf))
            buf = []
            continue
        buf.append(text[i])
        i += 1
    if buf:
        sentences.append("".join(buf))
    return [item for item in sentences if item]


def pack_text_pieces(pieces: list[_Piece], budget: int) -> list[_Piece]:
    """超长句硬切后，其余句子贪心合并到 body_budget。硬切片段不参与合并。"""
    expanded: list[_Piece] = []
    for piece in pieces:
        if len(piece.text) > budget:
            parts = _hard_split(piece.text, budget)
            for index, part in enumerate(parts):
                expanded.append(
                    _Piece(text=part, hard_split=True, gap=piece.gap if index == 0 else "")
                )
            continue
        expanded.append(piece)

    out: list[_Piece] = []
    buf: _Piece | None = None
    for piece in expanded:
        if piece.hard_split:
            if buf is not None:
                out.append(buf)
                buf = None
            out.append(piece)
            continue
        if buf is None:
            buf = _Piece(text=piece.text, gap="")
            continue
        joined = buf.text + piece.gap + piece.text
        if len(joined) <= budget:
            buf = _Piece(text=joined, gap="")
        else:
            out.append(buf)
            buf = _Piece(text=piece.text, gap="")
    if buf is not None:
        out.append(buf)
    return out


def sentence_starts(text: str, separators: list[str] | None = None) -> list[int]:
    seps = [item for item in (separators if separators is not None else DEFAULT_SENTENCE_SEPS) if item]
    if not seps:
        return [0]
    ordered = sorted(seps, key=len, reverse=True)
    starts = [0]
    i = 0
    n = len(text)
    while i < n:
        matched = next((sep for sep in ordered if text.startswith(sep, i)), None)
        if matched:
            i += len(matched)
            while True:
                again = next((sep for sep in ordered if text.startswith(sep, i)), None)
                if not again:
                    break
                i += len(again)
            while i < n and text[i] in CLOSERS:
                i += 1
            if i < n:
                starts.append(i)
            continue
        i += 1
    return starts


def overlap_suffix(
    prev: str, overlap: int, separators: list[str] | None = None
) -> str:
    """取上一块末尾最多 overlap 字；能从句子开头对齐就对齐。"""
    if overlap <= 0 or not prev:
        return ""
    if len(prev) <= overlap:
        return prev
    window_start = len(prev) - overlap
    starts = [pos for pos in sentence_starts(prev, separators) if pos >= window_start]
    if starts:
        return prev[starts[0] :]
    return prev[window_start:]


def _split_table_block(
    block: Block, section: Section, rule: ChunkRule, source_uri: str
) -> list[ChunkDraft]:
    content = block.content.strip("\n")
    if rule.table_policy == "keep":
        if len(content) <= rule.max_chunk_size:
            extra = {"table": True}
            if len(content) < rule.min_chunk_size:
                extra["short"] = True
            return [_draft(section, content, block, extra)]
        raise _oversize(
            source_uri,
            section,
            block,
            "table",
            len(content),
            rule,
            "策略要求整块保留。请拆分表格，或把 table_policy 改为 split_rows。",
        )
    return _split_table_rows(block, section, rule, source_uri)


def _split_table_rows(
    block: Block, section: Section, rule: ChunkRule, source_uri: str
) -> list[ChunkDraft]:
    lines = block.content.splitlines()
    if len(lines) < 2:
        raise _oversize(
            source_uri,
            section,
            block,
            "table",
            len(block.content),
            rule,
            "表格缺少表头或分隔行，无法按行拆分。",
        )
    header, sep, rows = lines[0], lines[1], lines[2:]
    prefix = header + "\n" + sep
    if len(prefix) > rule.max_chunk_size:
        raise _oversize(
            source_uri,
            section,
            block,
            "table",
            len(prefix),
            rule,
            "表头加分隔行已经超过最大块，无法安全拆分。",
        )
    if not rows:
        extra = {"table": True}
        if len(prefix) < rule.min_chunk_size:
            extra["short"] = True
        return [_draft(section, prefix, block, extra)]
    for row in rows:
        atom = prefix + "\n" + row
        if len(atom) > rule.max_chunk_size:
            raise _oversize(
                source_uri,
                section,
                block,
                "table",
                len(atom),
                rule,
                "某一行加表头超过最大块，无法再拆。请拆分单元格或调大 max_chunk_size。",
            )
    groups: list[list[str]] = []
    buf: list[str] = []
    for row in rows:
        candidate = prefix + "\n" + "\n".join(buf + [row])
        if buf and (
            len(candidate) > rule.max_chunk_size
            or (
                len(candidate) > rule.chunk_size
                and len(prefix + "\n" + "\n".join(buf)) <= rule.max_chunk_size
            )
        ):
            groups.append(buf)
            buf = [row]
            continue
        buf.append(row)
    if buf:
        groups.append(buf)
    out: list[ChunkDraft] = []
    for group in groups:
        text = prefix + "\n" + "\n".join(group)
        extra: dict = {"table": True}
        if len(text) < rule.min_chunk_size:
            extra["short"] = True
        out.append(_draft(section, text, block, extra))
    return out


def _split_code_block(
    block: Block, section: Section, rule: ChunkRule, source_uri: str
) -> list[ChunkDraft]:
    content = block.content.strip("\n")
    if rule.code_block_policy == "keep":
        if len(content) <= rule.max_chunk_size:
            extra = {"code_block": True}
            if len(content) < rule.min_chunk_size:
                extra["short"] = True
            return [_draft(section, content, block, extra)]
        raise _oversize(
            source_uri,
            section,
            block,
            "code",
            len(content),
            rule,
            "策略要求整块保留。请拆分代码，或把 code_block_policy 改为 split。",
        )
    return _split_code_lines(block, section, rule, source_uri)


def _split_code_lines(
    block: Block, section: Section, rule: ChunkRule, source_uri: str
) -> list[ChunkDraft]:
    lines = block.content.splitlines()
    if not lines or not lines[0].startswith("```"):
        raise _oversize(
            source_uri,
            section,
            block,
            "code",
            len(block.content),
            rule,
            "代码围栏不完整，无法按行拆分。",
        )
    opening = lines[0]
    closing = "```"
    inner = lines[1:-1] if lines[-1].strip() == "```" else lines[1:]
    for row in inner:
        atom = "\n".join([opening, row, closing])
        if len(atom) > rule.max_chunk_size:
            raise _oversize(
                source_uri,
                section,
                block,
                "code",
                len(atom),
                rule,
                "某一行加围栏超过最大块，无法再拆。请拆行或调大 max_chunk_size。",
            )
    groups: list[list[str]] = []
    buf: list[str] = []
    for row in inner:
        candidate = "\n".join([opening, *buf, row, closing])
        if buf and len(candidate) > rule.chunk_size:
            groups.append(buf)
            buf = [row]
            continue
        if buf and len(candidate) > rule.max_chunk_size:
            groups.append(buf)
            buf = [row]
            continue
        buf.append(row)
    if buf:
        groups.append(buf)
    out: list[ChunkDraft] = []
    for group in groups or [[]]:
        text = "\n".join([opening, *group, closing])
        extra: dict = {"code_block": True}
        if len(text) < rule.min_chunk_size:
            extra["short"] = True
        out.append(_draft(section, text, block, extra))
    return out


def _oversize(
    source_uri: str,
    section: Section,
    block: Block,
    kind: str,
    length: int,
    rule: ChunkRule,
    reason: str,
) -> OversizeBlockError:
    heading = section.heading or "(preamble)"
    kind_cn = "表格" if kind == "table" else "代码"
    uri = source_uri or "未知文档"
    message = (
        f"上传失败：{uri}\n"
        f"{kind_cn}「{heading}」第 {block.start_line}–{block.end_line} 行\n"
        f"长度 {length}，超过最大块 {rule.max_chunk_size}\n"
        f"原因：{reason}"
    )
    return OversizeBlockError(
        message,
        source_uri=source_uri,
        heading=heading,
        block_kind=kind,
        start_line=block.start_line,
        end_line=block.end_line,
        length=length,
        max_chunk_size=rule.max_chunk_size,
        reason=reason,
    )


def _merge_short(drafts: list[ChunkDraft], rule: ChunkRule) -> list[ChunkDraft]:
    budget = body_budget(rule)
    if len(drafts) <= 1:
        if drafts and len(drafts[0].content) < rule.min_chunk_size:
            drafts[0].metadata["short"] = True
        return drafts
    result = list(drafts)
    changed = True
    while changed:
        changed = False
        i = 0
        while i < len(result):
            item = result[i]
            if _protected(item) or _is_hard(item) or len(item.content) >= rule.min_chunk_size:
                i += 1
                continue
            if i + 1 < len(result) and not _protected(result[i + 1]) and not _is_hard(result[i + 1]):
                merged = item.content + "\n" + result[i + 1].content
                if len(merged) <= budget:
                    item.content = merged
                    item.metadata.pop("short", None)
                    item.metadata.pop("hard_split", None)
                    if len(item.content) < rule.min_chunk_size:
                        item.metadata["short"] = True
                    result.pop(i + 1)
                    changed = True
                    continue
            if i > 0 and not _protected(result[i - 1]) and not _is_hard(result[i - 1]):
                merged = result[i - 1].content + "\n" + item.content
                if len(merged) <= budget:
                    result[i - 1].content = merged
                    result[i - 1].metadata.pop("short", None)
                    result[i - 1].metadata.pop("hard_split", None)
                    if len(result[i - 1].content) < rule.min_chunk_size:
                        result[i - 1].metadata["short"] = True
                    result.pop(i)
                    changed = True
                    continue
            item.metadata["short"] = True
            i += 1
    return result


def _apply_overlap(drafts: list[ChunkDraft], rule: ChunkRule) -> list[ChunkDraft]:
    if rule.chunk_overlap <= 0 or len(drafts) < 2:
        return drafts
    for i in range(1, len(drafts)):
        prev, cur = drafts[i - 1], drafts[i]
        if _protected(prev) or _protected(cur):
            continue
        tail = overlap_suffix(
            prev.content, rule.chunk_overlap, sentence_separators(rule.separators)
        )
        if not tail:
            continue
        combined = tail + cur.content
        if len(combined) > rule.chunk_size:
            keep = rule.chunk_size - len(cur.content)
            if keep <= 0:
                continue
            tail = tail[-keep:]
            combined = tail + cur.content
        cur.content = combined
        if len(cur.content) >= rule.min_chunk_size:
            cur.metadata.pop("short", None)
        else:
            cur.metadata["short"] = True
    return drafts


def _protected(draft: ChunkDraft) -> bool:
    meta = draft.metadata or {}
    return bool(meta.get("table") or meta.get("code_block"))


def _is_hard(draft: ChunkDraft) -> bool:
    return bool((draft.metadata or {}).get("hard_split"))


def _hard_split(text: str, size: int) -> list[str]:
    return [text[i : i + size] for i in range(0, len(text), size) if text[i : i + size]]
