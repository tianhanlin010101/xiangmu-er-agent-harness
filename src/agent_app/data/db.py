"""只读查询：强制租户条件、超时、行数上限。无 DSN 时用内存演示库。"""

from datetime import date, timedelta

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

from agent_app.config import Settings
from agent_app.deps import RunContext
from agent_app.obs.logging import log_event

_SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    tenant_id TEXT NOT NULL,
    store_id TEXT NOT NULL,
    order_no TEXT NOT NULL,
    status TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    qty INTEGER NOT NULL,
    amount REAL NOT NULL,
    phone TEXT NOT NULL,
    recipient TEXT NOT NULL,
    address TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delay_reason TEXT,
    PRIMARY KEY (tenant_id, order_no)
);
CREATE TABLE IF NOT EXISTS logistics (
    tenant_id TEXT NOT NULL,
    order_no TEXT NOT NULL,
    carrier TEXT NOT NULL,
    tracking_no TEXT NOT NULL,
    latest TEXT NOT NULL,
    timeline TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skus (
    tenant_id TEXT NOT NULL,
    sku_id TEXT NOT NULL,
    title TEXT NOT NULL,
    price REAL NOT NULL,
    stock INTEGER NOT NULL,
    on_sale INTEGER NOT NULL,
    category TEXT NOT NULL,
    PRIMARY KEY (tenant_id, sku_id)
);
CREATE TABLE IF NOT EXISTS sales_daily (
    tenant_id TEXT NOT NULL,
    day TEXT NOT NULL,
    gmv REAL NOT NULL,
    orders INTEGER NOT NULL,
    refund_rate REAL NOT NULL,
    PRIMARY KEY (tenant_id, day)
);
CREATE TABLE IF NOT EXISTS funnels (
    tenant_id TEXT NOT NULL,
    day TEXT NOT NULL,
    impress INTEGER NOT NULL,
    click INTEGER NOT NULL,
    cart INTEGER NOT NULL,
    order_cnt INTEGER NOT NULL,
    pay INTEGER NOT NULL,
    PRIMARY KEY (tenant_id, day)
);
CREATE TABLE IF NOT EXISTS policies (
    tenant_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    source TEXT NOT NULL
);
"""


def make_engine(settings: Settings) -> Engine:
    dsn = (settings.db_dsn or "").strip()
    if dsn:
        engine = create_engine(dsn, future=True, pool_pre_ping=True)
    else:
        engine = create_engine(
            "sqlite://",
            future=True,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    _ensure_schema(engine)
    if not dsn:
        _seed_demo(engine)
    return engine


def query(
    engine: Engine,
    sql: str,
    params: dict,
    ctx: RunContext,
    *,
    timeout_ms: int,
    max_rows: int,
) -> list[dict]:
    sql, params = _inject_tenant(sql, params, ctx.tenant_id)
    try:
        with engine.connect() as conn:
            if conn.dialect.name == "sqlite":
                conn.execute(text(f"PRAGMA busy_timeout={int(timeout_ms)}"))
            result = conn.execute(text(sql), params)
            rows = [dict(row._mapping) for row in result]
    except Exception as exc:
        log_event(
            "error",
            trace_id=ctx.request_id,
            tenant=ctx.tenant_id,
            node="db",
            tool="query",
            ok=False,
            error=type(exc).__name__,
        )
        raise
    if len(rows) > max_rows:
        rows = rows[:max_rows]
    return rows


def _inject_tenant(sql: str, params: dict, tenant_id: str) -> tuple[str, dict]:
    bound = dict(params)
    bound["_tenant_id"] = tenant_id
    wrapped = f"SELECT * FROM ({sql}) AS _q WHERE tenant_id = :_tenant_id"
    return wrapped, bound


def _ensure_schema(engine: Engine) -> None:
    with engine.begin() as conn:
        for statement in _SCHEMA.split(";"):
            stmt = statement.strip()
            if stmt:
                conn.execute(text(stmt))


def _seed_demo(engine: Engine) -> None:
    with engine.begin() as conn:
        existing = conn.execute(text("SELECT COUNT(*) FROM orders")).scalar()
        if existing:
            return
        today = date.today()
        orders = [
            {
                "tenant_id": "demo",
                "store_id": "store-1",
                "order_no": "20261201001",
                "status": "已发货",
                "sku_id": "SKU-A01",
                "qty": 1,
                "amount": 199.0,
                "phone": "13812341234",
                "recipient": "张伟",
                "address": "北京市朝阳区酒仙桥路1号",
                "created_at": f"{today - timedelta(days=9)} 10:12:00",
                "delay_reason": None,
            },
            {
                "tenant_id": "demo",
                "store_id": "store-1",
                "order_no": "20261209001",
                "status": "待发货",
                "sku_id": "SKU-A01",
                "qty": 2,
                "amount": 398.0,
                "phone": "13900001111",
                "recipient": "李娜",
                "address": "上海市浦东新区世纪大道200号",
                "created_at": f"{today - timedelta(days=1)} 18:40:00",
                "delay_reason": "仓库缺货，预计明日补货发出",
            },
            {
                "tenant_id": "demo",
                "store_id": "store-1",
                "order_no": "20261208001",
                "status": "退款中",
                "sku_id": "SKU-B02",
                "qty": 1,
                "amount": 59.0,
                "phone": "13755556666",
                "recipient": "王芳",
                "address": "广州市天河区体育西路100号",
                "created_at": f"{today - timedelta(days=2)} 09:20:00",
                "delay_reason": None,
            },
            {
                "tenant_id": "demo",
                "store_id": "store-1",
                "order_no": "20261207001",
                "status": "已签收",
                "sku_id": "SKU-C03",
                "qty": 1,
                "amount": 29.9,
                "phone": "13688889999",
                "recipient": "赵强",
                "address": "杭州市西湖区文三路200号",
                "created_at": f"{today - timedelta(days=3)} 14:05:00",
                "delay_reason": None,
            },
            {
                "tenant_id": "other",
                "store_id": "store-x",
                "order_no": "99999999999",
                "status": "已发货",
                "sku_id": "SKU-X",
                "qty": 1,
                "amount": 1.0,
                "phone": "13000000000",
                "recipient": "外人",
                "address": "深圳市南山区科技园",
                "created_at": f"{today} 00:00:00",
                "delay_reason": None,
            },
        ]
        conn.execute(
            text(
                """
                INSERT INTO orders (
                    tenant_id, store_id, order_no, status, sku_id, qty, amount,
                    phone, recipient, address, created_at, delay_reason
                ) VALUES (
                    :tenant_id, :store_id, :order_no, :status, :sku_id, :qty, :amount,
                    :phone, :recipient, :address, :created_at, :delay_reason
                )
                """
            ),
            orders,
        )
        conn.execute(
            text(
                """
                INSERT INTO logistics (tenant_id, order_no, carrier, tracking_no, latest, timeline)
                VALUES (:tenant_id, :order_no, :carrier, :tracking_no, :latest, :timeline)
                """
            ),
            [
                {
                    "tenant_id": "demo",
                    "order_no": "20261201001",
                    "carrier": "顺丰",
                    "tracking_no": "SF1234567890",
                    "latest": "运输中：杭州转运中心已发出",
                    "timeline": "已揽收 > 杭州转运 > 运输中",
                }
            ],
        )
        conn.execute(
            text(
                """
                INSERT INTO skus (tenant_id, sku_id, title, price, stock, on_sale, category)
                VALUES (:tenant_id, :sku_id, :title, :price, :stock, :on_sale, :category)
                """
            ),
            [
                {
                    "tenant_id": "demo",
                    "sku_id": "SKU-A01",
                    "title": "降噪无线耳机",
                    "price": 199.0,
                    "stock": 3,
                    "on_sale": 1,
                    "category": "数码配件",
                },
                {
                    "tenant_id": "demo",
                    "sku_id": "SKU-B02",
                    "title": "编织数据线",
                    "price": 59.0,
                    "stock": 50,
                    "on_sale": 1,
                    "category": "数码配件",
                },
                {
                    "tenant_id": "demo",
                    "sku_id": "SKU-C03",
                    "title": "液态硅胶手机壳",
                    "price": 29.9,
                    "stock": 8,
                    "on_sale": 1,
                    "category": "手机配件",
                },
                {
                    "tenant_id": "demo",
                    "sku_id": "SKU-D04",
                    "title": "磁吸支架",
                    "price": 39.0,
                    "stock": 2,
                    "on_sale": 1,
                    "category": "车载配件",
                },
            ],
        )
        sales = []
        funnels = []
        for offset in range(14):
            day = (today - timedelta(days=13 - offset)).isoformat()
            dip = 0.7 if offset >= 7 else 1.0
            sales.append(
                {
                    "tenant_id": "demo",
                    "day": day,
                    "gmv": round(18000 * dip + offset * 120, 2),
                    "orders": int(90 * dip + offset),
                    "refund_rate": 0.08 if offset >= 7 else 0.04,
                }
            )
            funnels.append(
                {
                    "tenant_id": "demo",
                    "day": day,
                    "impress": 20000,
                    "click": int(2400 * dip),
                    "cart": int(600 * dip),
                    "order_cnt": int(120 * dip),
                    "pay": int(90 * dip),
                }
            )
        conn.execute(
            text(
                "INSERT INTO sales_daily (tenant_id, day, gmv, orders, refund_rate) "
                "VALUES (:tenant_id, :day, :gmv, :orders, :refund_rate)"
            ),
            sales,
        )
        conn.execute(
            text(
                "INSERT INTO funnels (tenant_id, day, impress, click, cart, order_cnt, pay) "
                "VALUES (:tenant_id, :day, :impress, :click, :cart, :order_cnt, :pay)"
            ),
            funnels,
        )
        conn.execute(
            text(
                "INSERT INTO policies (tenant_id, doc_id, title, body, source) "
                "VALUES (:tenant_id, :doc_id, :title, :body, :source)"
            ),
            [
                {
                    "tenant_id": "demo",
                    "doc_id": "P-7DAY",
                    "title": "七天无理由退货",
                    "body": "签收次日起7天内可申请无理由退货；影响二次销售的拆封商品除外。运费由买家承担，质量问题由卖家承担。",
                    "source": "平台规则/售后政策",
                },
                {
                    "tenant_id": "demo",
                    "doc_id": "P-FAKE",
                    "title": "假货包赔",
                    "body": "经鉴定为假货的，店铺按实付金额三倍赔付，并承担往返运费。",
                    "source": "平台规则/消费者保障",
                },
                {
                    "tenant_id": "demo",
                    "doc_id": "P-SHIP",
                    "title": "发货时效",
                    "body": "现货订单支付后48小时内发货；预售以商品页承诺为准。缺货须在24小时内联系买家改期或退款。",
                    "source": "店铺规则/物流",
                },
            ],
        )
