"""规则校验、切片校验。错误信息用中文并带修复提示。"""

from __future__ import annotations

import hashlib

from datetime import date

from agent_app.knowledge.exceptions import ChunkError, ParseError, RuleInvalid
from agent_app.knowledge.models import ChunkDraft, ChunkRule


def validate_rule(rule: ChunkRule) -> None:
    """用途：切块前检查规则硬约束和业务范围。不合法则抛 RuleInvalid。"""
    if rule.mode not in {"default", "custom"}:
        raise RuleInvalid("规则 mode 只能是 default 或 custom。")
    if rule.min_chunk_size < 50:
        raise RuleInvalid("最小块不能小于 50。请把 min_chunk_size 调到 50 或以上。")
    if rule.max_chunk_size > 4000:
        raise RuleInvalid("最大块不能超过 4000。请把 max_chunk_size 调到 4000 或以下。")
    if rule.min_chunk_size > rule.chunk_size:
        raise RuleInvalid(
            f"最小块 {rule.min_chunk_size} 不能大于目标大小 {rule.chunk_size}。"
            "请调大 chunk_size 或调小 min_chunk_size。"
        )
    if rule.chunk_size > rule.max_chunk_size:
        raise RuleInvalid(
            f"目标大小 {rule.chunk_size} 不能大于最大块 {rule.max_chunk_size}。"
            "请调小 chunk_size 或调大 max_chunk_size。"
        )
    if not 100 <= rule.chunk_size <= 2000:
        raise RuleInvalid("目标大小必须在 100 到 2000 之间。请调整 chunk_size。")
    if not 50 <= rule.min_chunk_size <= 1000:
        raise RuleInvalid("最小块必须在 50 到 1000 之间。请调整 min_chunk_size。")
    if not 200 <= rule.max_chunk_size <= 4000:
        raise RuleInvalid("最大块必须在 200 到 4000 之间。请调整 max_chunk_size。")
    if rule.chunk_overlap < 0:
        raise RuleInvalid("重叠不能为负数。请把 overlap 调到 0 或以上。")
    if rule.chunk_overlap > 500:
        raise RuleInvalid("重叠不能超过 500。请把 overlap 调小。")
    if rule.chunk_overlap >= rule.chunk_size:
        raise RuleInvalid(
            f"重叠 {rule.chunk_overlap} 必须小于目标大小 {rule.chunk_size}。"
            "请调小 overlap 或调大 chunk_size。"
        )
    if rule.max_overlap_ratio < 0.1 or rule.max_overlap_ratio > 0.5:
        raise RuleInvalid("最大重叠比例必须在 0.1 到 0.5 之间。请调整 max_overlap_ratio。")
    ratio = rule.chunk_overlap / rule.chunk_size if rule.chunk_size else 1
    if ratio > rule.max_overlap_ratio + 1e-9:
        raise RuleInvalid(
            f"重叠比例 {ratio:.3f} 超过上限 {rule.max_overlap_ratio}。"
            "请调小 overlap 或调大 chunk_size。"
        )
    budget = rule.chunk_size - rule.chunk_overlap
    if budget < rule.min_chunk_size:
        raise RuleInvalid(
            f"目标大小减去重叠后只剩 {budget}，小于最小块 {rule.min_chunk_size}。"
            "请调小 overlap，或调大 chunk_size / 调小 min_chunk_size。"
        )
    _validate_separators(rule.separators)
    if not rule.heading_levels:
        raise RuleInvalid("标题层级不能为空数组。请设置为例如 [2, 3]。")
    for level in rule.heading_levels:
        if not isinstance(level, int) or level < 1 or level > 6:
            raise RuleInvalid(
                f"标题层级 {level} 非法。heading_levels 必须是 1 到 6 的整数。"
            )
    if rule.table_policy not in {"keep", "split_rows"}:
        raise RuleInvalid("table_policy 只能是 keep 或 split_rows。")
    if rule.code_block_policy not in {"keep", "split"}:
        raise RuleInvalid("code_block_policy 只能是 keep 或 split。")


def _validate_separators(separators: list) -> None:
    if not separators:
        raise RuleInvalid("分隔符不能为空数组。请至少提供一个分隔符，最后一项必须是空字符串。")
    if any(not isinstance(item, str) for item in separators):
        raise RuleInvalid("分隔符必须都是字符串。请不要传入数字或空值。")
    if separators[-1] != "":
        raise RuleInvalid("分隔符最后一项必须是空字符串，作为硬切兜底。请在 separators 末尾加上 \"\"。")
    if any(item == "" for item in separators[:-1]):
        raise RuleInvalid("空字符串只能出现在分隔符最后一项，作为硬切兜底。")


def validate_effective_range(
    effective_from: date | None, effective_to: date | None, *, source: str = ""
) -> None:
    if effective_from and effective_to and effective_to < effective_from:
        where = f"{source}：" if source else ""
        raise ParseError(
            f"{where}有效期结束 {effective_to.isoformat()} 早于开始 {effective_from.isoformat()}。"
            "请把 effective_to 调到同一天或更晚。"
        )


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_chunks(
    drafts: list[ChunkDraft], rule: ChunkRule, *, source_uri: str = ""
) -> None:
    """用途：入库前检查每一块。任一块不合法则整篇失败。"""
    if not drafts:
        raise ChunkError("没有切出任何切片。请检查文档是否为空，或放宽切块规则。")
    for index, draft in enumerate(drafts, start=1):
        content = draft.content
        meta = draft.metadata or {}
        is_table = bool(meta.get("table"))
        is_code = bool(meta.get("code_block"))
        kind = "表格" if is_table else "代码" if is_code else "文字"
        if not content:
            raise ChunkError(_locate(draft, index, source_uri, kind, 0, 0, "正文为空。"))
        if rule.trim_whitespace and content != content.strip():
            raise ChunkError(
                _locate(draft, index, source_uri, kind, len(content), rule.chunk_size, "首尾仍有空白。")
            )
        protected = is_table or is_code
        short = bool(meta.get("short"))
        n = len(content)
        if n > rule.max_chunk_size:
            raise ChunkError(
                _locate(
                    draft,
                    index,
                    source_uri,
                    kind,
                    n,
                    rule.max_chunk_size,
                    "超过最大块。请调大 max_chunk_size，或允许表格/代码按行拆。",
                )
            )
        if not protected and n > rule.chunk_size:
            raise ChunkError(
                _locate(
                    draft,
                    index,
                    source_uri,
                    kind,
                    n,
                    rule.chunk_size,
                    "普通文字不能超过目标大小。",
                )
            )
        if not protected and n < rule.min_chunk_size and not short:
            raise ChunkError(
                _locate(
                    draft,
                    index,
                    source_uri,
                    kind,
                    n,
                    rule.min_chunk_size,
                    "低于最小块且未标记 short。",
                )
            )
        if protected and n < rule.min_chunk_size and not short:
            raise ChunkError(
                _locate(
                    draft,
                    index,
                    source_uri,
                    kind,
                    n,
                    rule.min_chunk_size,
                    "表格/代码低于最小块，必须标记 short。",
                )
            )
        if meta.get("hard_split") and n < rule.min_chunk_size and not short:
            raise ChunkError(
                _locate(
                    draft,
                    index,
                    source_uri,
                    kind,
                    n,
                    rule.min_chunk_size,
                    "硬切片段低于最小块，必须标记 short。",
                )
            )
        if not meta.get("preamble") and not (draft.heading or "").strip():
            raise ChunkError(
                _locate(draft, index, source_uri, kind, n, rule.chunk_size, "不是 preamble，标题不能为空。")
            )
        if is_table and not _table_has_header(content):
            raise ChunkError(
                _locate(draft, index, source_uri, kind, n, rule.max_chunk_size, "表格缺少表头或分隔行。")
            )
        if is_code and not _code_fenced(content):
            raise ChunkError(
                _locate(draft, index, source_uri, kind, n, rule.max_chunk_size, "代码围栏未成对闭合。")
            )
        expected = content_sha256(content)
        actual = meta.get("content_hash") or expected
        if actual != expected:
            raise ChunkError(
                _locate(draft, index, source_uri, kind, n, rule.chunk_size, "content_hash 与正文不一致。")
            )


def _locate(
    draft: ChunkDraft,
    index: int,
    source_uri: str,
    kind: str,
    length: int,
    limit: int,
    reason: str,
) -> str:
    heading = draft.heading or "(preamble)"
    uri = source_uri or f"第 {index} 块"
    return (
        f"上传失败：{uri}\n"
        f"{kind}「{heading}」第 {draft.source_start_line}–{draft.source_end_line} 行\n"
        f"长度 {length}，上限 {limit}\n"
        f"原因：{reason}"
    )


def _table_has_header(content: str) -> bool:
    lines = [line for line in content.splitlines() if line.strip()]
    if len(lines) < 2:
        return False
    return lines[0].lstrip().startswith("|") and _is_table_sep(lines[1])


def _code_fenced(content: str) -> bool:
    text = content.strip()
    if not text.startswith("```"):
        return False
    return text.endswith("```") and text.count("```") >= 2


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
    if body.startswith(":") :
        body = body[1:]
    if body.endswith(":"):
        body = body[:-1]
    return set(body) <= {"-"} and len(body) >= 3
