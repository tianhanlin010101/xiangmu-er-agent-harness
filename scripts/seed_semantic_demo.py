"""建 semantic_demo 表并灌样例。默认只灌 8 行金样例，避免冲掉 11 月四个固定数字。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.semantic.fixture import FIXTURE_STORE, FIXTURE_TENANT, NOVEMBER_TOTALS, RANDOM_STORE
from agent_app.semantic.seed import seed_fixture, seed_random


def main() -> int:
    parser = argparse.ArgumentParser(description="灌入语义层演示数据")
    parser.add_argument(
        "--random",
        action="store_true",
        help=f"额外向 store_id={RANDOM_STORE} 插入约 120 行随机数据，不影响金样例",
    )
    args = parser.parse_args()
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        print("失败：未配置 POSTGRES_DSN")
        return 1
    import psycopg
    from psycopg.rows import dict_row

    try:
        conn = psycopg.connect(settings.postgres_dsn, row_factory=dict_row, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001
        print(f"失败：连不上 PostgreSQL（{exc}）。可先用 scripts/demo_semantic.py 看别名匹配。")
        return 1

    with conn:
        seed_fixture(conn)
        print("已写入 8 行金样例 tenant=demo store=store-1")
        if args.random:
            seed_random(conn)
            print(f"已写入随机数据 tenant=demo store={RANDOM_STORE}")
        conn.commit()
        _print_november(conn)
    return 0


def _print_november(conn) -> None:
    from agent_app.semantic.layer import build_semantic_layer

    layer = build_semantic_layer(load_settings())
    start, end = "2026-11-01", "2026-12-01"
    print("== 2026-11 金样例 ==")
    for metric_id, expected in NOVEMBER_TOTALS.items():
        metric = layer.get(metric_id)
        assert metric is not None
        rows = conn.execute(
            metric.sql,
            {
                "tenant_id": FIXTURE_TENANT,
                "store_id": FIXTURE_STORE,
                "start": start,
                "end": end,
            },
        ).fetchall()
        value = float(rows[0]["value"]) if rows else 0.0
        ok = "ok" if abs(value - expected) < 0.01 else "MISMATCH"
        print(f"  {metric_id}: {value:.2f} (期望 {expected:.0f}) {ok}")


if __name__ == "__main__":
    raise SystemExit(main())
