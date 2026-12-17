"""HTTP 骨架：探活、请求 ID、统一错误。全部假依赖，不读 .env、不连外部服务。"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

from fastapi import HTTPException
from fastapi.testclient import TestClient

from agent_app.api.errors import AppError
from agent_app.api.execution import ExecutionService
from agent_app.api.main import create_app
from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.tasks.runner import TaskRunner
from agent_app.tasks.store import FakeTaskStore

ROOT = Path(__file__).resolve().parents[1]
_IMPORT_SCRIPT = """
import importlib
import agent_app.config as config

def boom(*args, **kwargs):
    raise AssertionError("import-time side effect")

config.load_settings = boom
container = importlib.import_module("agent_app.container")
container.build_deps = boom
importlib.import_module("agent_app.api.main")
print("import-ok")
"""


class FakeCloser:
    def __init__(self) -> None:
        self.saver = None
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def _fake_settings():
    return SimpleNamespace(
        api_key=None,
        api_tenant_id="demo",
        api_store_id="store-1",
        api_operator_id="api",
        api_max_concurrency=2,
        api_shutdown_timeout=0.2,
        agent_max_steps=8,
        app_env="dev",
        task_store="none",
        checkpointer="memory",
        task_lease_seconds=30,
        task_heartbeat_seconds=10,
        task_reaper_interval_seconds=15,
        task_waiting_ttl_seconds=900,
        task_idempotency_ttl_seconds=86400,
    )


def _fake_deps(mcp_host=None, checkpointer=None):
    return SimpleNamespace(
        settings=SimpleNamespace(agent_max_steps=8),
        mcp_host=mcp_host,
        checkpointer=checkpointer,
        task_store=FakeTaskStore(),
    )


def _make_app(mcp_host=None, checkpointer=None, deps_calls: list | None = None):
    calls = deps_calls if deps_calls is not None else []
    host = mcp_host if mcp_host is not None else FakeCloser()
    ckpt = checkpointer if checkpointer is not None else FakeCloser()

    def settings_loader():
        return _fake_settings()

    def deps_factory(settings):
        calls.append(settings)
        return _fake_deps(mcp_host=host, checkpointer=ckpt)

    return create_app(settings_loader=settings_loader, deps_factory=deps_factory), host, ckpt, calls


def test_import_does_not_load_settings() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_SCRIPT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "import-ok" in result.stdout
    defaults = create_app.__kwdefaults__ or {}
    assert defaults.get("settings_loader") is load_settings
    assert defaults.get("deps_factory") is build_deps


def test_lifespan_builds_runner_and_closes() -> None:
    app, host, ckpt, calls = _make_app()
    order: list[str] = []
    host_close = host.close
    ckpt_close = ckpt.close

    def _host_close() -> None:
        order.append("mcp")
        host_close()

    def _ckpt_close() -> None:
        order.append("checkpointer")
        ckpt_close()

    host.close = _host_close
    ckpt.close = _ckpt_close
    with TestClient(app) as client:
        assert len(calls) == 1
        assert isinstance(client.app.state.runner, TaskRunner)
        assert isinstance(client.app.state.execution, ExecutionService)
        assert client.app.state.settings.api_max_concurrency == 2
        exec_close = client.app.state.execution.close

        def _exec_close() -> None:
            order.append("execution")
            exec_close()

        client.app.state.execution.close = _exec_close
        assert host.closed == 0
        assert ckpt.closed == 0
    assert host.closed == 1
    assert ckpt.closed == 1
    assert order == ["execution", "mcp", "checkpointer"]


def test_healthz_ok() -> None:
    app, _host, _ckpt, _calls = _make_app()
    with TestClient(app) as client:
        response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers.get("X-Request-Id")


def test_404_and_405_use_error_envelope() -> None:
    app, _host, _ckpt, _calls = _make_app()
    with TestClient(app) as client:
        missing = client.get("/no-such-route")
        wrong = client.post("/healthz")
    assert missing.status_code == 404
    body = missing.json()["error"]
    assert body["code"] == "not_found"
    assert body["details"] is None
    assert missing.headers.get("X-Request-Id") == body["request_id"]
    assert wrong.status_code == 405
    allowed = wrong.json()["error"]
    assert allowed["code"] == "method_not_allowed"
    assert wrong.headers.get("X-Request-Id") == allowed["request_id"]
    allow = wrong.headers.get("allow") or ""
    methods = {part.strip().upper() for part in allow.split(",") if part.strip()}
    assert "GET" in methods


def test_http_exception_keeps_headers() -> None:
    app, _host, _ckpt, _calls = _make_app()

    @app.get("/_test/unauth")
    def unauth() -> dict:
        raise HTTPException(
            status_code=401,
            detail="未授权",
            headers={"WWW-Authenticate": "Bearer"},
        )

    with TestClient(app) as client:
        response = client.get("/_test/unauth")
    assert response.status_code == 401
    assert response.headers.get("www-authenticate") == "Bearer"
    error = response.json()["error"]
    assert error["code"] == "http_error"
    assert error["message"] == "未授权"
    assert error["details"] is None
    assert response.headers.get("X-Request-Id") == error["request_id"]


def test_422_omits_raw_input() -> None:
    app, _host, _ckpt, _calls = _make_app()

    @app.get("/_test/q")
    def need_int(q: int) -> dict:
        return {"q": q}

    with TestClient(app) as client:
        response = client.get("/_test/q", params={"q": "not-int"})
    assert response.status_code == 422
    payload = response.json()
    error = payload["error"]
    assert error["code"] == "validation_error"
    assert error["message"] == "请求参数不合法"
    assert response.headers.get("X-Request-Id") == error["request_id"]
    raw = json.dumps(payload, ensure_ascii=False)
    assert "not-int" not in raw
    assert isinstance(error["details"], list)
    assert error["details"]
    assert {"loc", "msg", "type"} <= set(error["details"][0])
    assert all("input" not in item for item in error["details"])


def test_500_hides_exception_text() -> None:
    app, _host, _ckpt, _calls = _make_app()

    @app.get("/_test/boom")
    def boom() -> dict:
        raise RuntimeError("secret detail")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/_test/boom")
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "internal_error"
    assert error["message"] == "服务器内部错误"
    assert error["details"] is None
    assert "secret detail" not in response.text
    assert response.headers.get("X-Request-Id") == error["request_id"]


def test_app_error_passthrough() -> None:
    app, _host, _ckpt, _calls = _make_app()

    @app.get("/_test/app-error")
    def fail() -> dict:
        raise AppError("not_found", "资源不存在", status_code=404, details={"id": "x"})

    with TestClient(app) as client:
        response = client.get("/_test/app-error")
    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "not_found"
    assert error["message"] == "资源不存在"
    assert error["details"] == {"id": "x"}
    assert response.headers.get("X-Request-Id") == error["request_id"]


def test_app_error_jsonable_details() -> None:
    item_id = UUID("12345678-1234-5678-1234-567812345678")
    when = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    app, _host, _ckpt, _calls = _make_app()

    @app.get("/_test/app-error-types")
    def fail() -> dict:
        raise AppError(
            "bad_request",
            "参数无效",
            status_code=400,
            details={"id": item_id, "at": when},
        )

    with TestClient(app) as client:
        response = client.get("/_test/app-error-types")
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "bad_request"
    assert error["message"] == "参数无效"
    assert error["details"]["id"] == str(item_id)
    assert error["details"]["at"].startswith("2026-12-17T12:00:00")
    assert response.headers.get("X-Request-Id") == error["request_id"]
