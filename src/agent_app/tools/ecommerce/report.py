"""经营数据只读工具。报表不缓存。"""

from datetime import datetime

from langchain_core.tools import tool

from agent_app.data.db import query
from agent_app.runtime import current_ctx, current_deps
from agent_app.tools.result import Ref, ToolResult


def _dump(result: ToolResult) -> str:
    return result.model_dump_json(exclude_none=True)


def _dates(start_date: str, end_date: str) -> str | None:
    try:
        start = datetime.strptime(start_date, "%Y-%m-%d")
        end = datetime.strptime(end_date, "%Y-%m-%d")
    except ValueError:
        return "错误：日期格式必须是 YYYY-MM-DD"
    if end < start:
        return "错误：结束日期不能早于开始日期"
    if (end - start).days > 90:
        return "错误：查询跨度不能超过 90 天"
    return None


@tool
def sales_report(start_date: str, end_date: str, granularity: str = "day") -> str:
    """查询区间内的 GMV、订单量、客单价、退款率，granularity 取 day/week。"""
    bad = _dates(start_date, end_date)
    if bad:
        return _dump(ToolResult(ok=False, summary=bad, error=bad))
    if granularity not in {"day", "week"}:
        return _dump(ToolResult(ok=False, summary="granularity 只支持 day 或 week", error="参数不合法"))
    deps = current_deps()
    ctx = current_ctx()
    rows = query(
        deps.db,
        "SELECT tenant_id, day, gmv, orders, refund_rate FROM sales_daily "
        "WHERE day >= :start_date AND day <= :end_date ORDER BY day",
        {"start_date": start_date, "end_date": end_date},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    if not rows:
        return _dump(ToolResult(ok=True, summary="该区间没有经营数据", data=[], total=0))
    gmv = sum(row["gmv"] for row in rows)
    orders = sum(row["orders"] for row in rows)
    aov = round(gmv / orders, 2) if orders else 0
    refund = round(sum(row["refund_rate"] for row in rows) / len(rows), 4)
    summary = (
        f"{start_date} 至 {end_date} GMV {round(gmv, 2)}，订单 {orders} 笔，"
        f"客单价 {aov}，平均退款率 {round(refund * 100, 2)}%。"
    )
    data = rows
    if granularity == "week":
        data = _bucket_week(rows)
    return _dump(
        ToolResult(
            ok=True,
            summary=summary[:300],
            data=data,
            refs=[Ref(kind="report", id=f"sales-{start_date}-{end_date}", label="销售报表")],
            total=len(data),
        )
    )


@tool
def conversion_funnel(start_date: str, end_date: str) -> str:
    """查询曝光→点击→加购→下单→支付的转化漏斗与各层转化率。"""
    bad = _dates(start_date, end_date)
    if bad:
        return _dump(ToolResult(ok=False, summary=bad, error=bad))
    deps = current_deps()
    ctx = current_ctx()
    rows = query(
        deps.db,
        "SELECT tenant_id, day, impress, click, cart, order_cnt, pay FROM funnels "
        "WHERE day >= :start_date AND day <= :end_date ORDER BY day",
        {"start_date": start_date, "end_date": end_date},
        ctx,
        timeout_ms=deps.settings.db_statement_timeout_ms,
        max_rows=deps.settings.db_max_rows,
    )
    if not rows:
        return _dump(ToolResult(ok=True, summary="该区间没有漏斗数据", data=[], total=0))
    impress = sum(row["impress"] for row in rows)
    click = sum(row["click"] for row in rows)
    cart = sum(row["cart"] for row in rows)
    order_cnt = sum(row["order_cnt"] for row in rows)
    pay = sum(row["pay"] for row in rows)
    ctr = round(click / impress * 100, 2) if impress else 0
    cvr = round(pay / click * 100, 2) if click else 0
    summary = (
        f"曝光 {impress} → 点击 {click}（CTR {ctr}%）→ 加购 {cart} → 下单 {order_cnt} → 支付 {pay}（点击到支付 {cvr}%）。"
    )
    funnel = {
        "impress": impress,
        "click": click,
        "cart": cart,
        "order": order_cnt,
        "pay": pay,
        "ctr": ctr,
        "click_to_pay": cvr,
    }
    return _dump(
        ToolResult(
            ok=True,
            summary=summary[:300],
            data=funnel,
            refs=[Ref(kind="report", id=f"funnel-{start_date}-{end_date}", label="转化漏斗")],
            total=1,
        )
    )


def _bucket_week(rows: list[dict]) -> list[dict]:
    buckets: dict[str, dict] = {}
    for row in rows:
        key = row["day"][:8] + str((int(row["day"][8:10]) - 1) // 7)
        item = buckets.setdefault(key, {"week": key, "gmv": 0.0, "orders": 0, "refund_rate": 0.0, "n": 0})
        item["gmv"] += row["gmv"]
        item["orders"] += row["orders"]
        item["refund_rate"] += row["refund_rate"]
        item["n"] += 1
    out = []
    for item in buckets.values():
        n = item.pop("n")
        item["refund_rate"] = round(item["refund_rate"] / n, 4)
        item["gmv"] = round(item["gmv"], 2)
        out.append(item)
    return out
