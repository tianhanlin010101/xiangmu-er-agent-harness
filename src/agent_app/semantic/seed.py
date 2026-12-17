"""建 semantic_demo 表并灌样例。脚本和集成测试共用。"""

from __future__ import annotations

import random
from datetime import datetime, timedelta
from pathlib import Path

from agent_app.semantic.fixture import (
    FIXTURE_STORE,
    FIXTURE_TENANT,
    RANDOM_STORE,
    fixture_rows,
)

SCHEMA_SQL = Path(__file__).with_name("migrations").joinpath("001_demo.sql").read_text(
    encoding="utf-8"
)
INSERT_SQL = """
INSERT INTO semantic_demo.order_item_fact (
  tenant_id, store_id, order_id, item_id, order_status,
  created_at, paid_at, shipped_at, signed_at, confirmed_at, cash_received_at,
  item_amount, refund_amount, shipping_fee, tax_amount, channel, category, sku
) VALUES (
  %(tenant_id)s, %(store_id)s, %(order_id)s, %(item_id)s, %(order_status)s,
  %(created_at)s, %(paid_at)s, %(shipped_at)s, %(signed_at)s, %(confirmed_at)s,
  %(cash_received_at)s, %(item_amount)s, %(refund_amount)s, %(shipping_fee)s,
  %(tax_amount)s, %(channel)s, %(category)s, %(sku)s
)
"""


def run_sql(conn, script: str) -> None:
    """用途：按分号拆开跑 DDL。输入：连接 + SQL 文本。输出：无。"""
    for statement in script.split(";"):
        sql = statement.strip()
        if sql:
            conn.execute(sql)


def seed_fixture(conn) -> int:
    """用途：建表并灌 8 行金样例。输入：可写连接。输出：写入行数。调用方负责 commit。"""
    run_sql(conn, SCHEMA_SQL)
    conn.execute(
        """
        DELETE FROM semantic_demo.order_item_fact
        WHERE tenant_id = %s AND store_id = %s
        """,
        (FIXTURE_TENANT, FIXTURE_STORE),
    )
    rows = fixture_rows()
    for row in rows:
        conn.execute(INSERT_SQL, row)
    return len(rows)


def seed_random(conn) -> int:
    """用途：向 store-random 灌约 120 行。输入：可写连接。输出：写入行数。不影响金样例。"""
    run_sql(conn, SCHEMA_SQL)
    conn.execute(
        """
        DELETE FROM semantic_demo.order_item_fact
        WHERE tenant_id = %s AND store_id = %s
        """,
        (FIXTURE_TENANT, RANDOM_STORE),
    )
    rows = random_rows()
    for row in rows:
        conn.execute(INSERT_SQL, row)
    return len(rows)


def random_rows() -> list[dict]:
    """用途：随机演示行。输入：无。输出：store-random 的字典列表。"""
    rng = random.Random(42)
    statuses = (
        ["created"] * 10
        + ["paid"] * 15
        + ["shipped"] * 20
        + ["signed"] * 30
        + ["confirmed"] * 20
        + ["cancelled"] * 5
    )
    channels = ["app", "web", "store"]
    categories = ["apparel", "shoes", "acc"]
    start = datetime(2026, 10, 1, 10, 0)
    rows: list[dict] = []
    for index in range(120):
        status = rng.choice(statuses)
        created = start + timedelta(days=rng.randint(0, 70), hours=rng.randint(0, 20))
        paid = created + timedelta(days=rng.randint(0, 2)) if status != "cancelled" else None
        if status == "created":
            paid = None
        shipped = (paid or created) + timedelta(days=1) if status in {"shipped", "signed", "confirmed"} else None
        signed = shipped + timedelta(days=1) if status in {"signed", "confirmed"} and shipped else None
        confirmed = signed + timedelta(days=2) if status == "confirmed" and signed else None
        amount = rng.randint(100, 5000)
        refund = 0.0
        if status in {"signed", "confirmed"} and rng.random() < 0.2:
            refund = round(amount * rng.uniform(0.1, 0.5), 2)
        shipping = rng.randint(0, 30)
        cash = None
        if paid is not None and rng.random() < 0.8:
            cash = paid + timedelta(days=rng.randint(1, 7))
        rows.append(
            {
                "tenant_id": FIXTURE_TENANT,
                "store_id": RANDOM_STORE,
                "order_id": f"R{index:04d}",
                "item_id": "i1",
                "order_status": status,
                "created_at": created,
                "paid_at": paid,
                "shipped_at": shipped,
                "signed_at": signed,
                "confirmed_at": confirmed,
                "cash_received_at": cash,
                "item_amount": amount,
                "refund_amount": refund,
                "shipping_fee": shipping,
                "tax_amount": 0,
                "channel": rng.choice(channels),
                "category": rng.choice(categories),
                "sku": f"SKU-R{index:04d}",
            }
        )
    return rows
