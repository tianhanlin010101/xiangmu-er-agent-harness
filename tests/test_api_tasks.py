"""HTTP 任务接口：假执行服务，不连模型 / 数据库。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient
from pydantic import SecretStr

from agent_app.api.execution import ExecutionService
from agent_app.api.main import create_app
from agent_app.deps import RunContext
from agent_app.tasks.store import FakeTaskStore
from test_api_skeleton import FakeCloser, _fake_deps
from test_execution_service import ScriptedRunner

AUTH = {"X-API-Key": "test-secret"}


def H(key: str) -> dict[str, str]:
    return {"X-API-Key": "test-secret", "Idempotency-Key": key}


def _settings(api_key="test-secret"):
    return SimpleNamespace(
        api_key=SecretStr(api_key) if api_key else None,
        api_tenant_id="demo",
        api_store_id="store-1",
        api_operator_id="api",
        api_max_concurrency=2,
        api_shutdown_timeout=2.0,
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


def _client(store=None, runner=None, api_key="test-secret", max_concurrency=2):
    store = store or FakeTaskStore()
    runner = runner or ScriptedRunner(store)
    host = FakeCloser()
    ckpt = FakeCloser()

    def settings_loader():
        return _settings(api_key)

    def deps_factory(settings):
        return _fake_deps(mcp_host=host, checkpointer=ckpt)

    app = create_app(settings_loader=settings_loader, deps_factory=deps_factory)
    client = TestClient(app)
    client.__enter__()
    client.app.state.execution.close()
    svc = ExecutionService(
        runner,
        store,
        max_concurrency=max_concurrency,
        shutdown_timeout=2.0,
        start_reaper=False,
        metrics=getattr(client.app.state, "metrics", None),
    )
    client.app.state.execution = svc
    client.app.state.settings = _settings(api_key)
    return client, svc, store, runner


def _close(client, svc) -> None:
    try:
        svc.close()
    finally:
        client.__exit__(None, None, None)


def test_healthz_no_api_key() -> None:
    client, svc, _store, _runner = _client()
    try:
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
    finally:
        _close(client, svc)


def test_chat_auth_and_forbid_tenant_fields() -> None:
    client, svc, _store, _runner = _client()
    try:
        missing = client.post("/v1/chat", json={"question": "hi"})
        assert missing.status_code == 401
        assert missing.json()["error"]["code"] == "unauthorized"
        assert "www-authenticate" not in {k.lower() for k in missing.headers}

        wrong = client.post(
            "/v1/chat",
            json={"question": "hi"},
            headers={"X-API-Key": "nope"},
        )
        assert wrong.status_code == 401
        assert wrong.json()["error"]["code"] == "unauthorized"

        extra = client.post(
            "/v1/chat",
            json={"question": "hi", "tenant_id": "evil"},
            headers=H("k-extra"),
        )
        assert extra.status_code == 422
        assert extra.json()["error"]["code"] == "validation_error"

        store_id = client.post(
            "/v1/chat",
            json={"question": "hi", "store_id": "x"},
            headers=H("k-store"),
        )
        assert store_id.status_code == 422
    finally:
        _close(client, svc)


def test_empty_api_key_rejects_business() -> None:
    client, svc, _store, _runner = _client(api_key="")
    try:
        assert client.get("/healthz").status_code == 200
        response = client.post(
            "/v1/chat",
            json={"question": "hi"},
            headers={"X-API-Key": "test-secret"},
        )
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthorized"
    finally:
        _close(client, svc)


def test_chat_poll_completed_waiting_failed_views() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        created = client.post(
            "/v1/chat",
            json={"question": "12+3", "session_id": "s-ok"},
            headers=H("k-ok"),
        )
        assert created.status_code == 202
        body = created.json()
        assert body["status"] in {"running", "completed"}
        assert body["session_id"] == "s-ok"
        assert "tenant_id" not in body
        assert runner.start_done.wait(timeout=2)
        polled = client.get(f"/v1/tasks/{body['task_id']}", headers=AUTH)
        assert polled.status_code == 200
        done = polled.json()
        assert done["status"] == "completed"
        assert done["answer"] == "ok-answer"
        assert done["interrupt"] is None
        assert done["error"] is None

        waiter = ScriptedRunner(store, start_mode="waiting")
        svc._runner = waiter
        waiting_resp = client.post(
            "/v1/chat",
            json={"question": "收入", "session_id": "s-wait"},
            headers=H("k-wait"),
        )
        assert waiting_resp.status_code == 202
        assert waiter.start_done.wait(timeout=2)
        waiting = client.get(
            f"/v1/tasks/{waiting_resp.json()['task_id']}", headers=AUTH
        ).json()
        assert waiting["status"] == "waiting"
        assert waiting["answer"] is None
        assert waiting["error"] is None
        assert waiting["interrupt"]["type"] == "metric_choice"

        boom = ScriptedRunner(store, start_mode="error")
        svc._runner = boom
        failed_resp = client.post(
            "/v1/chat",
            json={"question": "boom", "session_id": "s-fail"},
            headers=H("k-fail"),
        )
        assert failed_resp.status_code == 202
        assert boom.start_done.wait(timeout=2)
        failed = client.get(
            f"/v1/tasks/{failed_resp.json()['task_id']}", headers=AUTH
        ).json()
        assert failed["status"] == "failed"
        assert failed["answer"] is None
        assert failed["error"] == "任务执行失败"
        assert "secret-failure-xyz" not in failed["error"]
        raw = client.get(
            f"/v1/tasks/{failed_resp.json()['task_id']}", headers=AUTH
        ).text
        assert "secret-failure-xyz" not in raw
    finally:
        _close(client, svc)


def test_resume_cancel_and_405() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        created = client.post(
            "/v1/chat",
            json={"question": "收入", "session_id": "s-hitl"},
            headers=H("k-hitl"),
        )
        assert created.status_code == 202
        assert runner.start_done.wait(timeout=2)
        task_id = created.json()["task_id"]

        cancelled = client.post(f"/v1/tasks/{task_id}/cancel", headers=AUTH)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        waiter = ScriptedRunner(store, start_mode="waiting")
        svc._runner = waiter
        created2 = client.post(
            "/v1/chat",
            json={"question": "收入", "session_id": "s-hitl-2"},
            headers=H("k-hitl-2"),
        )
        assert created2.status_code == 202
        assert waiter.start_done.wait(timeout=2)
        waiter_id = created2.json()["task_id"]
        waiting_row = store.get_by_task_id(waiter_id, "demo", "store-1")
        assert waiting_row is not None and waiting_row.status == "waiting"
        resumed = client.post(
            f"/v1/tasks/{waiter_id}/resume",
            json={"choice": "1"},
            headers=H("k-resume"),
        )
        assert resumed.status_code == 202
        assert waiter.resume_done.wait(timeout=2)
        final = client.get(f"/v1/tasks/{waiter_id}", headers=AUTH).json()
        assert final["status"] == "completed"
        assert final["answer"] == "resumed:1"

        missing = client.get("/v1/tasks/nope", headers=AUTH)
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"

        wrong = client.post("/healthz")
        assert wrong.status_code == 405
        assert wrong.json()["error"]["code"] == "method_not_allowed"
        assert wrong.headers.get("X-Request-Id") == wrong.json()["error"]["request_id"]
    finally:
        _close(client, svc)


def test_get_task_requires_key_and_hides_other_tenant() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        created = client.post(
            "/v1/chat", json={"question": "hi", "session_id": "s-x"}, headers=H("k-x")
        )
        assert runner.start_done.wait(timeout=2)
        task_id = created.json()["task_id"]
        no_key = client.get(f"/v1/tasks/{task_id}")
        assert no_key.status_code == 401

        other_ctx = RunContext(
            tenant_id="other",
            store_id="store-1",
            session_id="s-other",
            request_id="r",
        )
        store.create(other_ctx, "alien-task", "q")
        hidden = client.get("/v1/tasks/alien-task", headers=AUTH)
        assert hidden.status_code == 404
        assert hidden.json()["error"]["code"] == "not_found"
    finally:
        _close(client, svc)


def test_generated_session_id_and_busy_envelope() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    runner.start_hold.clear()
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        first = client.post("/v1/chat", json={"question": "a"}, headers=H("k-gen"))
        assert first.status_code == 202
        session_id = first.json()["session_id"]
        assert session_id
        assert runner.start_seen.wait(timeout=2)
        busy = client.post(
            "/v1/chat",
            json={"question": "b", "session_id": session_id},
            headers=H("k-gen-2"),
        )
        assert busy.status_code == 409
        error = busy.json()["error"]
        assert error["code"] == "session_busy"
        assert error["details"] is None or "active_task_id" in (error["details"] or {})
        assert busy.headers.get("X-Request-Id") == error["request_id"]
    finally:
        runner.start_hold.set()
        _close(client, svc)


def test_idempotency_key_required_replay_and_conflict() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store)
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        missing = client.post(
            "/v1/chat", json={"question": "hi", "session_id": "s-id"}, headers=AUTH
        )
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "validation_error"

        first = client.post(
            "/v1/chat",
            json={"question": "same", "session_id": "s-id"},
            headers=H("same-key"),
        )
        assert first.status_code == 202
        assert runner.start_done.wait(timeout=2)
        task_id = first.json()["task_id"]
        replay = client.post(
            "/v1/chat",
            json={"question": "same", "session_id": "s-id"},
            headers=H("same-key"),
        )
        assert replay.status_code == 202
        assert replay.json()["task_id"] == task_id
        assert len(store._rows) == 1
        conflict = client.post(
            "/v1/chat",
            json={"question": "other", "session_id": "s-id"},
            headers=H("same-key"),
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_conflict"
    finally:
        _close(client, svc)


def test_task_list_readyz_metrics_and_waiting_ttl() -> None:
    store = FakeTaskStore()
    runner = ScriptedRunner(store, start_mode="waiting")
    client, svc, store, runner = _client(store=store, runner=runner)
    try:
        created = client.post(
            "/v1/chat",
            json={"question": "收入", "session_id": "s-list"},
            headers=H("k-list"),
        )
        assert created.status_code == 202
        assert runner.start_done.wait(timeout=2)
        polled = client.get(
            f"/v1/tasks/{created.json()['task_id']}", headers=AUTH
        )
        assert polled.status_code == 200
        body = polled.json()
        assert body["status"] == "waiting"
        assert body["waiting_expires_at"] is not None
        listed = client.get(
            "/v1/tasks",
            params={"session_id": "s-list", "status": "waiting"},
            headers=AUTH,
        )
        assert listed.status_code == 200
        payload = listed.json()
        assert len(payload["items"]) == 1
        assert payload["items"][0]["task_id"] == body["task_id"]
        assert payload["next_cursor"] is None
        bad_status = client.get(
            "/v1/tasks", params={"session_id": "s-list", "status": "nope"}, headers=AUTH
        )
        assert bad_status.status_code == 422
        bad_cursor = client.get(
            "/v1/tasks",
            params={"session_id": "s-list", "cursor": "%%%"},
            headers=AUTH,
        )
        assert bad_cursor.status_code == 422
        assert bad_cursor.json()["error"]["code"] == "validation_error"
        array_cursor = client.get(
            "/v1/tasks",
            params={"session_id": "s-list", "cursor": "W10"},
            headers=AUTH,
        )
        assert array_cursor.status_code == 422
        assert array_cursor.json()["error"]["code"] == "validation_error"
        ready = client.get("/readyz")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ok"}
        metrics = client.get("/metrics", headers=AUTH)
        assert metrics.status_code == 200
        text = metrics.text
        assert "agent_http_requests_total" in text
        assert "agent_tasks_accepted_total" in text
        assert "agent_idempotency_total" in text
        assert "agent_task_executions_total" in text
        assert 'outcome="waiting"' in text
        assert "agent_tasks_by_status" in text
        assert 'status="waiting"' in text
        assert "agent_task_executions_in_flight" in text
        assert "agent_task_execution_duration_seconds" in text
        assert "agent_tasks_finished_total" not in text
        assert "agent_tasks_in_flight" not in text
        no_key = client.get("/metrics")
        assert no_key.status_code == 401
        from datetime import datetime, timedelta, timezone

        store.expire_waiting(datetime.now(timezone.utc) + timedelta(hours=1))
        gone = store.get_by_task_id(body["task_id"], "demo", "store-1")
        assert gone is not None and gone.status == "expired"
        resume = client.post(
            f"/v1/tasks/{body['task_id']}/resume",
            json={"choice": "1"},
            headers=H("k-exp-resume"),
        )
        assert resume.status_code == 409
        assert resume.json()["error"]["code"] == "invalid_task_state"
        nxt = client.post(
            "/v1/chat",
            json={"question": "下一问", "session_id": "s-list"},
            headers=H("k-after-exp"),
        )
        assert nxt.status_code == 202
    finally:
        _close(client, svc)


def test_prod_env_fails_without_postgres_or_key() -> None:
    from fastapi.testclient import TestClient
    import pytest

    def settings_loader():
        return SimpleNamespace(
            app_env="prod",
            task_store="none",
            checkpointer="memory",
            api_key=None,
        )

    app = create_app(settings_loader=settings_loader, deps_factory=lambda s: SimpleNamespace())
    with pytest.raises(RuntimeError, match="TASK_STORE"):
        with TestClient(app):
            pass

    def settings_no_key():
        return SimpleNamespace(
            app_env="prod",
            task_store="postgres",
            checkpointer="postgres",
            api_key=None,
        )

    app2 = create_app(settings_loader=settings_no_key, deps_factory=lambda s: SimpleNamespace())
    with pytest.raises(RuntimeError, match="API_KEY"):
        with TestClient(app2):
            pass
