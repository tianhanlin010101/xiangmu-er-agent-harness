"""不调大模型，演示别名匹配和四口径。无 PG 时打印金样例预期值。"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.semantic.executor import NullRunner
from agent_app.semantic.fixture import FIXTURE_STORE, FIXTURE_TENANT, NOVEMBER_TOTALS
from agent_app.semantic.layer import build_semantic_layer


def main() -> int:
    settings = load_settings()
    layer = build_semantic_layer(settings)
    candidates = layer.find("收入")
    print('== find("收入") ==')
    print(f"候选 {len(candidates)} 个")
    for item in candidates:
        print(f"  {item.metric_id}: {item.difference}")

    print("\n== 2026-11 四口径 ==")
    if isinstance(layer.runner, NullRunner):
        print("无 PG（NullRunner）。下面是金样例预期值：")
        for metric_id, value in NOVEMBER_TOTALS.items():
            print(f"  {metric_id}: {value:.0f}")
        return 0

    start, end = date(2026, 11, 1), date(2026, 12, 1)
    for metric_id, expected in NOVEMBER_TOTALS.items():
        metric = layer.get(metric_id)
        assert metric is not None
        rows, _truncated = layer.runner.run(
            metric.sql,
            {
                "tenant_id": FIXTURE_TENANT,
                "store_id": FIXTURE_STORE,
                "start": start,
                "end": end,
            },
        )
        value = rows[0]["value"] if rows else 0
        print(f"  {metric_id}: {value} (期望 {expected:.0f})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
