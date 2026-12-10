"""订单与物流只读工具。"""

from langchain_core.tools import tool

from agent_app.data.db import query
from agent_app.runtime import current_ctx, current_deps
from agent_app.tools.result import Ref, ToolResult


def _dump(result: ToolResult) -> str:
    return result.model_dump_json(exclude_none=True)


@tool
def order_query(
    order_no: str | None = None,
    phone_tail: str | None = None,
    status: str | None = None,
    days: int = 7,
    limit: int = 20,
) -> str:
    """按订单号、买家手机尾号、订单状态、最近 N 天查询订单，返回摘要与明细。"""
    deps = current_deps()
    ctx = current_ctx()
    clauses = ["store_id = :store_id", "created_at >= :since"]
    params: dict = {"store_id": ctx.store_id, "since": _since(days), "limit": limit}
    if order_no:
        clauses.append("order_no = :order_no")
        params["order_no"] = order_no
    if phone_tail:
        clauses.append("phone LIKE :phone_tail")
        params["phone_tail"] = f"%{phone_tail}"
    if status:
        clauses.append("status = :status")
        params["status"] = status
    sql = (
        "SELECT tenant_id, order_no, status, sku_id, qty, amount, phone, recipient, "
        "address, created_at, delay_reason FROM orders WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at DESC LIMIT :limit"
    )
    cache_key = f"order:{ctx.tenant_id}:{order_no}:{phone_tail}:{status}:{days}:{limit}"
    cached = deps.cache.get(cache_key)
    if cached is not None:
        return cached
    rows = query(
        deps.db,
        sql,
        params,
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    if not rows:
        result = ToolResult(ok=True, summary="未找到符合条件的订单", data=[], total=0)
        payload = _dump(result)
        deps.cache.set(cache_key, payload)
        return payload
    first = rows[0]
    summary = (
        f"共 {len(rows)} 笔订单。最近一笔 {first['order_no']} 状态为{first['status']}，"
        f"商品 {first['sku_id']}。"
    )
    if first.get("delay_reason"):
        summary += f" 延迟原因：{first['delay_reason']}"
    result = ToolResult(
        ok=True,
        summary=summary[:300],
        data=rows,
        refs=[Ref(kind="order", id=row["order_no"], label=row["order_no"]) for row in rows[:5]],
        total=len(rows),
    )
    payload = _dump(result)
    deps.cache.set(cache_key, payload)
    return payload


@tool
def logistics_track(order_no: str) -> str:
    """按订单号查询物流轨迹与最新节点，用于回答"为什么还没到"。"""
    deps = current_deps()
    ctx = current_ctx()
    cache_key = f"logistics:{ctx.tenant_id}:{order_no}"
    cached = deps.cache.get(cache_key)
    if cached is not None:
        return cached
    rows = query(
        deps.db,
        "SELECT tenant_id, order_no, carrier, tracking_no, latest, timeline "
        "FROM logistics WHERE order_no = :order_no",
        {"order_no": order_no},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    if not rows:
        order_rows = query(
            deps.db,
            "SELECT tenant_id, order_no, status, delay_reason FROM orders WHERE order_no = :order_no",
            {"order_no": order_no},
            ctx,
            timeout_ms=deps.settings.db_statement_timeout_ms,
            max_rows=1,
        )
        if not order_rows:
            result = ToolResult(ok=False, summary="未找到该订单", error="订单不存在", total=0)
        else:
            reason = order_rows[0].get("delay_reason") or "尚未产生物流单"
            result = ToolResult(
                ok=True,
                summary=f"订单 {order_no} 当前{order_rows[0]['status']}，{reason}。",
                data=order_rows,
                refs=[Ref(kind="order", id=order_no, label=order_no)],
                total=1,
            )
        payload = _dump(result)
        deps.cache.set(cache_key, payload)
        return payload
    row = rows[0]
    result = ToolResult(
        ok=True,
        summary=f"订单 {order_no} 由{row['carrier']}承运，运单 {row['tracking_no']}，最新：{row['latest']}。",
        data=rows,
        refs=[Ref(kind="order", id=order_no, label=row["tracking_no"])],
        total=len(rows),
    )
    payload = _dump(result)
    deps.cache.set(cache_key, payload)
    return payload


def _since(days: int) -> str:
    from datetime import datetime, timedelta

    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d 00:00:00")
