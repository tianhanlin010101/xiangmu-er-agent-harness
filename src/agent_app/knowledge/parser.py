"""frontmatter、Markdown 分节、表格/代码块识别、确定性清洗。"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import yaml

from agent_app.knowledge.exceptions import ParseError

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
FENCE_RE = re.compile(r"^```(.*)$")


@dataclass
class Block:
    kind: str  # text / table / code
    content: str
    start_line: int
    end_line: int
    language: str = ""


@dataclass
class Section:
    heading: str
    heading_path: list[str]
    level: int | None
    start_line: int
    end_line: int
    blocks: list[Block] = field(default_factory=list)
    preamble: bool = False


@dataclass
class ParsedDocument:
    title: str
    doc_id: str
    version: str
    source_uri: str
    content_hash: str
    frontmatter: dict
    tenant_id: str | None
    store_id: str | None
    effective_from: date | None
    effective_to: date | None
    sections: list[Section]
    cleaned: str


def parse_file(path: str | Path, *, heading_levels: list[int]) -> ParsedDocument:
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ParseError(
            f"文档 {target} 不是 UTF-8。请另存为 UTF-8 后再上传。"
        ) from exc
    return parse_markdown(raw, source_uri=str(target), heading_levels=heading_levels)


def parse_markdown(text: str, *, source_uri: str, heading_levels: list[int]) -> ParsedDocument:
    cleaned = clean_text(text)
    front, body = split_frontmatter(cleaned)
    body_lines = body.splitlines()
    title = _optional_str(front.get("title")) or _first_h1(body_lines)
    if not title:
        raise ParseError(
            f"文档 {source_uri} 缺少标题。请在 frontmatter 写 title，或在正文加一级标题。"
        )
    sections = split_sections(body_lines, heading_levels=heading_levels)
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
    return ParsedDocument(
        title=title,
        doc_id=_optional_str(front.get("doc_key") or front.get("doc_id")) or "",
        version=_optional_str(front.get("version_label") or front.get("version")) or "",
        source_uri=source_uri,
        content_hash=digest,
        frontmatter=front,
        tenant_id=_optional_str(front.get("tenant_id")),
        store_id=_optional_str(front.get("store_id")),
        effective_from=_as_date(front.get("effective_from"), source_uri=source_uri),
        effective_to=_as_date(front.get("effective_to"), source_uri=source_uri),
        sections=sections,
        cleaned=cleaned,
    )


def clean_text(text: str) -> str:
    """统一换行为 LF，去掉行尾空白和文档首尾空行。不改正文、不合并代码块内空行。"""
    unified = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in unified.split("\n")]
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines) + ("\n" if lines else "")


def split_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---"):
        raise ParseError("文档必须以 YAML frontmatter 开头（第一行是 ---）。")
    rest = text[3:]
    if rest.startswith("\n"):
        rest = rest[1:]
    end = rest.find("\n---")
    if end < 0:
        raise ParseError("frontmatter 没有结束的 ---。请用三横线把 YAML 包起来。")
    raw_yaml = rest[:end]
    body = rest[end + 4 :]
    if body.startswith("\n"):
        body = body[1:]
    try:
        data = yaml.safe_load(raw_yaml) or {}
    except yaml.YAMLError as exc:
        raise ParseError(f"frontmatter YAML 无法解析：{exc}。请检查缩进和引号。") from exc
    if not isinstance(data, dict):
        raise ParseError("frontmatter 必须是键值对，不能是列表。")
    return data, body


def split_sections(lines: list[str], *, heading_levels: list[int]) -> list[Section]:
    levels = set(heading_levels)
    in_code = False
    events: list[tuple[int, str, str | None, int | None]] = []
    # Walk to find headings outside code fences; also detect unclosed fence.
    for index, line in enumerate(lines, start=1):
        fence = FENCE_RE.match(line.strip())
        if fence:
            in_code = not in_code
            continue
        if in_code:
            continue
        matched = HEADING_RE.match(line)
        if not matched:
            continue
        hashes, title = matched.group(1), matched.group(2).strip()
        events.append((index, title, "heading", len(hashes)))
    if in_code:
        raise ParseError("代码块没有闭合。请补上结束的 ```。")

    # H1 is document title: drop the heading line, do not start a section.
    h1_lines = {index for index, _title, _kind, heading_level in events if heading_level == 1}

    split_at: list[tuple[int, str, int]] = []
    for index, title, _kind, heading_level in events:
        if heading_level is None or heading_level == 1:
            continue
        if heading_level in levels:
            split_at.append((index, title, heading_level))

    current_path: dict[int, str] = {}
    sections: list[Section] = []

    def path_for(level: int, title: str) -> list[str]:
        for key in list(current_path):
            if key >= level:
                del current_path[key]
        current_path[level] = title
        return [current_path[key] for key in sorted(current_path)]

    bounds: list[tuple[int, int, str, int | None, bool]] = []
    if split_at:
        first_line = split_at[0][0]
        if first_line > 1:
            bounds.append((1, first_line - 1, "", None, True))
        for i, (line_no, title, level) in enumerate(split_at):
            end = split_at[i + 1][0] - 1 if i + 1 < len(split_at) else len(lines)
            bounds.append((line_no, end, title, level, False))
    else:
        if lines:
            bounds.append((1, len(lines), "", None, True))

    for start, end, title, heading_level, preamble in bounds:
        heading_path = path_for(heading_level, title) if heading_level is not None else []
        raw = _slice_lines(lines, start, end, skip_heading=not preamble, skip_h1=h1_lines)
        if not raw.strip() and not preamble:
            continue
        if not raw.strip() and preamble:
            continue
        blocks = extract_blocks(raw.splitlines(), start_offset=_content_start(start, preamble))
        sections.append(
            Section(
                heading=title,
                    heading_path=heading_path,
                    level=heading_level,
                start_line=start,
                end_line=end,
                blocks=blocks,
                preamble=preamble,
            )
        )
    return sections


def _content_start(heading_line: int, preamble: bool) -> int:
    return heading_line if preamble else heading_line + 1


def _slice_lines(
    lines: list[str], start: int, end: int, *, skip_heading: bool, skip_h1: set[int]
) -> str:
    kept: list[str] = []
    for line_no in range(start, end + 1):
        if line_no in skip_h1:
            continue
        if skip_heading and line_no == start:
            continue
        kept.append(lines[line_no - 1])
    while kept and kept[0] == "":
        kept.pop(0)
    while kept and kept[-1] == "":
        kept.pop()
    return "\n".join(kept)


def extract_blocks(lines: list[str], *, start_offset: int) -> list[Block]:
    blocks: list[Block] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        abs_start = start_offset + i
        if line.strip().startswith("```"):
            language = line.strip()[3:].strip()
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            if j >= n:
                raise ParseError("代码块没有闭合。请补上结束的 ```。")
            content = "\n".join(lines[i : j + 1])
            blocks.append(
                Block(
                    kind="code",
                    content=content,
                    start_line=abs_start,
                    end_line=start_offset + j,
                    language=language,
                )
            )
            i = j + 1
            continue
        if _looks_table_start(lines, i):
            j = i + 1
            while j < n and lines[j].lstrip().startswith("|"):
                j += 1
            content = "\n".join(lines[i:j])
            blocks.append(
                Block(
                    kind="table",
                    content=content,
                    start_line=abs_start,
                    end_line=start_offset + j - 1,
                )
            )
            i = j
            continue
        j = i + 1
        while j < n:
            if lines[j].strip().startswith("```") or _looks_table_start(lines, j):
                break
            j += 1
        content = "\n".join(lines[i:j]).strip("\n")
        if content.strip():
            blocks.append(
                Block(
                    kind="text",
                    content=content,
                    start_line=abs_start,
                    end_line=start_offset + j - 1,
                )
            )
        i = j
    return blocks


def _looks_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    first = lines[index].lstrip()
    second = lines[index + 1].lstrip()
    if not first.startswith("|"):
        return False
    return _is_table_sep(second)


def _is_table_sep(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("|"):
        return False
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    if not cells:
        return False
    return all(_is_sep_cell(cell) for cell in cells)


def _is_sep_cell(cell: str) -> bool:
    if not cell:
        return False
    body = cell.strip()
    if body.startswith(":"):
        body = body[1:]
    if body.endswith(":"):
        body = body[:-1]
    return set(body) <= {"-"} and len(body) >= 3


def _optional_str(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_h1(lines: list[str]) -> str | None:
    in_code = False
    for line in lines:
        if FENCE_RE.match(line.strip()):
            in_code = not in_code
            continue
        if in_code:
            continue
        matched = HEADING_RE.match(line)
        if matched and len(matched.group(1)) == 1:
            return matched.group(2).strip()
    return None


def _as_date(value, *, source_uri: str = "") -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        where = f"文档 {source_uri} 的" if source_uri else ""
        raise ParseError(
            f"{where}日期无法解析：{value}。请使用 YYYY-MM-DD。"
        ) from exc
