import uuid

import pytest

from agent_app.config import load_settings
from agent_app.deps import RunContext
from agent_app.memory.models import Turn
from agent_app.memory.short_term_store import PgShortTermStore


@pytest.mark.integration
def test_pg_short_term_persists_and_reloads() -> None:
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        store = PgShortTermStore(settings.postgres_dsn)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用（{exc}）")

    ctx = RunContext(
        tenant_id="mem-test",
        store_id="store-1",
        session_id=f"stm-{uuid.uuid4().hex}",
        request_id="r",
    )
    for index in range(1, 13):
        store.append(
            ctx,
            Turn(human=f"问{index}", ai=f"答{index}", index=index),
        )
    recent = store.load_recent(ctx, 10)
    assert [item.index for item in recent] == list(range(3, 13))
    with pytest.raises(Exception):
        store.append(ctx, Turn(human="问1", ai="答1", index=1))
