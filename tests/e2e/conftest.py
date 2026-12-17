"""E2E 故障演练：专用库、假 LLM、真实 uvicorn。未设置 E2E_POSTGRES_DSN 则 skip。"""

from __future__ import annotations

import os

import psycopg
import pytest
from fake_llm import FakeLlmServer
from harness import ApiHarness
from psycopg.rows import dict_row

from agent_app.semantic.seed import seed_fixture


def pytest_collection_modifyitems(config, items) -> None:
    for item in items:
        if "e2e" in item.keywords:
            item.add_marker(pytest.mark.e2e)


@pytest.fixture(scope="session")
def e2e_dsn() -> str:
    dsn = os.environ.get("E2E_POSTGRES_DSN", "").strip()
    if not dsn:
        pytest.skip(
            "未设置 E2E_POSTGRES_DSN。请指向专用测试库（例如 agent_e2e），"
            "不要回退到 .env 的 POSTGRES_DSN 或生产库。"
        )
    return dsn


@pytest.fixture(scope="session")
def e2e_seed(e2e_dsn: str) -> str:
    try:
        conn = psycopg.connect(e2e_dsn, row_factory=dict_row, connect_timeout=5)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"E2E_POSTGRES_DSN 连不上 PostgreSQL：{exc}")
    try:
        seed_fixture(conn)
        conn.commit()
    finally:
        conn.close()
    return e2e_dsn


@pytest.fixture
def stub():
    server = FakeLlmServer()
    server.start()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def api(e2e_seed: str, stub, tmp_path):
    harness = ApiHarness(e2e_seed, stub.base_url, tmp_path / "api.log")
    harness.start()
    try:
        yield harness
    finally:
        harness.close()
