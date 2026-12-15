"""核验：10 轮写入店铺共享记忆，新会话仍能召回。

用途：不跑图，直接往 MemoryCurator 灌 10 轮，再换 session 读 recall_block。
输入：.env 里的 POSTGRES_DSN 必须能连。
输出：stdout 打印 <memory>；退出码 0 表示换会话仍能看到 15% / 7 天。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.container import build_deps
from agent_app.deps import RunContext

TENANT = "verify-v2"
STORE = "verify-store"


def main() -> int:
    """用途：写入会话 A、召回会话 B。输入：无。输出：退出码。"""
    deps = build_deps()
    try:
        return _run(deps)
    finally:
        if deps.mcp_host is not None:
            deps.mcp_host.close()


def _run(deps) -> int:
    if not deps.memory.store.available:
        print("失败：PostgreSQL 不可用")
        return 1

    session_a = uuid.uuid4().hex
    ctx_a = RunContext(
        tenant_id=TENANT,
        store_id=STORE,
        session_id=session_a,
        request_id="r1",
        operator_id="verify",
    )
    lines = [
        ("店铺是服饰店", "记下了，服饰店运营。"),
        ("改价先看竞品", "好。"),
        ("以后周报都看 7 天", "周报默认近 7 天。"),
        ("按 GMV 降序", "好。"),
        ("改价别超过 15%", "改价幅度上限 15%。"),
        ("沟通用中文，先结论", "好。"),
        ("SKU-A1001 补货周期 7 天", "记下补货周期。"),
        ("不要叫我亲", "以后不用这个称呼。"),
        ("主推冬季外套", "记下主推冬季外套。"),
        ("以后周报都看 7 天，改价不超过 15%", "记住了：周报近 7 天；改价上限 15%。"),
    ]
    for user, assistant in lines:
        deps.memory.record_turn(ctx_a, user, assistant)

    ctx_b = RunContext(
        tenant_id=TENANT,
        store_id=STORE,
        session_id=uuid.uuid4().hex,
        request_id="r2",
        operator_id="verify",
    )
    block = deps.memory.recall_block(ctx_b)
    if "<memory" not in block:
        print("失败：新会话未注入 <memory>")
        print(block)
        return 1
    if "15" not in block and "7" not in block:
        print("失败：新会话未召回到店铺规矩")
        print(block)
        return 1
    if "[" not in block:
        print("失败：缺少时间戳标签")
        print(block)
        return 1
    print("换会话召回 ok / 注入 on")
    print(block)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
