"""商品与库存只读工具。"""

from langchain_core.tools import tool

from agent_app.data.db import query
from agent_app.runtime import current_ctx, current_deps
from agent_app.tools.result import Ref, ToolResult


def _dump(result: ToolResult) -> str:
    return result.model_dump_json(exclude_none=True)


@tool
def sku_detail(sku_id: str) -> str:
    """按 SKU 编码查询商品信息：标题、价格、库存、在售状态、类目。"""
    deps = current_deps()
    ctx = current_ctx()
    cache_key = f"sku:{ctx.tenant_id}:{sku_id}"
    cached = deps.cache.get(cache_key)
    if cached is not None:
        return cached
    rows = query(
        deps.db,
        "SELECT tenant_id, sku_id, title, price, stock, on_sale, category "
        "FROM skus WHERE sku_id = :sku_id",
        {"sku_id": sku_id},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=1,
    )
    if not rows:
        result = ToolResult(ok=False, summary=f"未找到 SKU {sku_id}", error="SKU 不存在")
        payload = _dump(result)
        deps.cache.set(cache_key, payload)
        return payload
    row = rows[0]
    on_sale = "在售" if row["on_sale"] else "下架"
    result = ToolResult(
        ok=True,
        summary=f"{row['title']}（{sku_id}）{on_sale}，售价 {row['price']}，库存 {row['stock']}，类目 {row['category']}。",
        data=row,
        refs=[Ref(kind="sku", id=sku_id, label=row["title"])],
        total=1,
    )
    payload = _dump(result)
    deps.cache.set(cache_key, payload)
    return payload


@tool
def stock_query(threshold: int = 10, limit: int = 20) -> str:
    """查询库存低于阈值的 SKU 列表，按库存升序。"""
    deps = current_deps()
    ctx = current_ctx()
    rows = query(
        deps.db,
        "SELECT tenant_id, sku_id, title, price, stock, on_sale, category "
        "FROM skus WHERE stock < :threshold ORDER BY stock ASC LIMIT :limit",
        {"threshold": threshold, "limit": limit},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    if not rows:
        return _dump(ToolResult(ok=True, summary=f"没有库存低于 {threshold} 的 SKU", data=[], total=0))
    names = "、".join(f"{row['sku_id']}({row['stock']})" for row in rows[:5])
    result = ToolResult(
        ok=True,
        summary=f"共 {len(rows)} 个 SKU 库存低于 {threshold}：{names}。",
        data=rows,
        refs=[Ref(kind="sku", id=row["sku_id"], label=row["title"]) for row in rows[:5]],
        total=len(rows),
    )
    return _dump(result)
