"""平台规则与退换货政策检索。"""

from langchain_core.tools import tool

from agent_app.data.db import query
from agent_app.runtime import current_ctx, current_deps
from agent_app.tools.result import ToolResult


@tool
def policy_search(question: str, top_k: int = 3) -> str:
    """检索平台规则与退换货政策，返回最相关的 top_k 条及出处。"""
    deps = current_deps()
    ctx = current_ctx()
    rows = query(
        deps.db,
        "SELECT tenant_id, doc_id, title, body, source FROM policies",
        {},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    scored = sorted(rows, key=lambda row: _score(question, row), reverse=True)
    picked = [row for row in scored if _score(question, row) > 0][:top_k]
    if not picked:
        picked = scored[:top_k]
    if not picked:
        return ToolResult(ok=True, summary="知识库暂无匹配政策", data=[], total=0).model_dump_json(
            exclude_none=True
        )
    titles = "；".join(f"{row['title']}（{row['source']}）" for row in picked)
    return ToolResult(
        ok=True,
        summary=f"找到 {len(picked)} 条相关政策：{titles}"[:300],
        data=picked,
        total=len(picked),
    ).model_dump_json(exclude_none=True)


def _score(question: str, row: dict) -> int:
    blob = f"{row['title']}{row['body']}"
    return sum(1 for token in _tokens(question) if token and token in blob)


def _tokens(question: str) -> list[str]:
    parts = []
    buf = ""
    for char in question:
        if char.isalnum() or "\u4e00" <= char <= "\u9fff":
            buf += char
        else:
            if buf:
                parts.append(buf)
                buf = ""
    if buf:
        parts.append(buf)
    if len(question) >= 2:
        parts.extend(question[i : i + 2] for i in range(len(question) - 1))
    return parts
