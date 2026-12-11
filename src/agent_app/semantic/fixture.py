"""8 行金样例。tenant=demo / store=store-1，2026 年 11 月四个口径固定。"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")
FIXTURE_TENANT = "demo"
FIXTURE_STORE = "store-1"
RANDOM_STORE = "store-random"

# 2026-11：GMV 9400 / 签收 7800 / 确认 3300 / 回款 6730
NOVEMBER_TOTALS = {
    "revenue.gmv": 9400.0,
    "revenue.signed": 7800.0,
    "revenue.confirmed": 3300.0,
    "revenue.cash": 6730.0,
}


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZONE)


def fixture_rows() -> list[dict]:
    """用途：固定 8 行。输入：无。输出：可插入 order_item_fact 的字典列表。"""
    rows = [
        ("O1", "i1", "confirmed", "2026-11-01 10:00:00", "2026-11-02 10:00:00",
         "2026-11-02 18:00:00", "2026-11-03 12:00:00", "2026-11-05 09:00:00",
         "2026-11-04 16:00:00", 1000, 0, 10),
        ("O2", "i1", "signed", "2026-11-02 10:00:00", "2026-11-03 10:00:00",
         "2026-11-03 18:00:00", "2026-11-04 12:00:00", None,
         "2026-11-03 16:00:00", 2000, 200, 0),
        ("O3", "i1", "shipped", "2026-11-03 10:00:00", "2026-11-04 10:00:00",
         "2026-11-04 18:00:00", None, None, None, 1500, 0, 0),
        ("O4", "i1", "created", "2026-11-04 10:00:00", None, None, None, None, None,
         800, 0, 0),
        ("O5", "i1", "cancelled", "2026-11-05 10:00:00", None, None, None, None, None,
         900, 0, 0),
        ("O6", "i1", "confirmed", "2026-10-30 10:00:00", "2026-10-31 10:00:00",
         "2026-10-31 18:00:00", "2026-11-01 12:00:00", "2026-11-10 09:00:00",
         "2026-11-02 16:00:00", 1200, 0, 20),
        ("O7", "i1", "signed", "2026-11-06 10:00:00", "2026-11-07 10:00:00",
         "2026-11-07 18:00:00", "2026-11-08 12:00:00", "2026-12-02 09:00:00",
         "2026-11-09 16:00:00", 3000, 300, 0),
        ("O8", "i1", "confirmed", "2026-11-07 10:00:00", "2026-11-08 10:00:00",
         "2026-11-08 18:00:00", "2026-11-09 12:00:00", "2026-11-10 09:00:00",
         None, 1100, 0, 0),
    ]
    out: list[dict] = []
    for item in rows:
        (order_id, item_id, status, created, paid, shipped, signed, confirmed,
         cash, amount, refund, shipping) = item
        out.append(
            {
                "tenant_id": FIXTURE_TENANT,
                "store_id": FIXTURE_STORE,
                "order_id": order_id,
                "item_id": item_id,
                "order_status": status,
                "created_at": _ts(created),
                "paid_at": _ts(paid) if paid else None,
                "shipped_at": _ts(shipped) if shipped else None,
                "signed_at": _ts(signed) if signed else None,
                "confirmed_at": _ts(confirmed) if confirmed else None,
                "cash_received_at": _ts(cash) if cash else None,
                "item_amount": amount,
                "refund_amount": refund,
                "shipping_fee": shipping,
                "tax_amount": 0,
                "channel": "app",
                "category": "apparel",
                "sku": f"SKU-{order_id}",
            }
        )
    return out
