"""FastAPI 应用工厂与探活。导入本模块不读配置、不连外部服务。"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import Response

from agent_app.api.errors import AppError, register_error_handlers
from agent_app.api.execution import ExecutionService
from agent_app.api.observability import CONTENT_TYPE, ApiMetrics
from agent_app.api.routes import router
from agent_app.api.security import Principal, require_principal
from agent_app.config import load_settings, require_api_runtime
from agent_app.container import build_deps
from agent_app.factory import AgentFactory
from agent_app.tasks.runner import TaskRunner

logger = logging.getLogger("agent_app.api")


def _api_key_configured(settings) -> bool:
    raw = getattr(settings, "api_key", None)
    if raw is None:
        return False
    if hasattr(raw, "get_secret_value"):
        return bool(str(raw.get_secret_value() or "").strip())
    return bool(str(raw).strip())


def create_app(
    *,
    settings_loader: Callable = load_settings,
    deps_factory: Callable = build_deps,
) -> FastAPI:
    """用途：构造 FastAPI 应用。输入：可选的配置/依赖工厂。输出：未启动的 app。"""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings = settings_loader()
        require_api_runtime(settings)
        deps = deps_factory(settings)
        execution = None
        try:
            import agent_app.graph.builder  # noqa: F401

            graph = AgentFactory.create("react", deps)
            runner = TaskRunner(graph, deps)
            if not _api_key_configured(settings):
                logger.warning("未配置 API_KEY，业务接口将返回 401")
            metrics = ApiMetrics()
            execution = ExecutionService(
                runner,
                deps.task_store,
                max_concurrency=int(getattr(settings, "api_max_concurrency", 12) or 12),
                shutdown_timeout=float(getattr(settings, "api_shutdown_timeout", 10.0) or 10.0),
                lease_seconds=float(getattr(settings, "task_lease_seconds", 30) or 30),
                heartbeat_seconds=float(getattr(settings, "task_heartbeat_seconds", 10) or 10),
                reaper_interval_seconds=float(
                    getattr(settings, "task_reaper_interval_seconds", 15) or 15
                ),
                waiting_ttl_seconds=float(getattr(settings, "task_waiting_ttl_seconds", 900) or 900),
                idempotency_ttl_seconds=float(
                    getattr(settings, "task_idempotency_ttl_seconds", 86400) or 86400
                ),
                metrics=metrics,
            )
            app.state.deps = deps
            app.state.runner = runner
            app.state.execution = execution
            app.state.settings = settings
            app.state.metrics = metrics
            yield
        finally:
            if execution is not None:
                try:
                    execution.close()
                except Exception:  # noqa: BLE001
                    logger.warning("关闭执行服务失败", exc_info=True)
            if getattr(deps, "mcp_host", None) is not None:
                try:
                    deps.mcp_host.close()
                except Exception:  # noqa: BLE001
                    logger.warning("关闭 MCP 失败", exc_info=True)
            if getattr(deps, "checkpointer", None) is not None:
                try:
                    deps.checkpointer.close()
                except Exception:  # noqa: BLE001
                    logger.warning("关闭 checkpointer 失败", exc_info=True)

    app = FastAPI(title="agent-app", lifespan=lifespan)
    register_error_handlers(app)
    app.include_router(router)

    @app.middleware("http")
    async def add_request_id(request: Request, call_next):
        request_id = uuid.uuid4().hex
        request.state.request_id = request_id
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        metrics = getattr(request.app.state, "metrics", None)
        if metrics is not None:
            route = request.scope.get("route")
            template = getattr(route, "path", None) or "unmatched"
            metrics.observe_http(
                request.method,
                template,
                response.status_code,
                time.perf_counter() - started,
            )
        return response

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """用途：进程探活。输入：无。输出：{"status": "ok"}。不查外部依赖。"""
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(request: Request) -> dict[str, str]:
        """用途：任务存储就绪。失败 503。不查模型或 MCP。"""
        deps = getattr(request.app.state, "deps", None)
        store = getattr(deps, "task_store", None) if deps is not None else None
        if store is None or not store.ping():
            raise AppError("service_unavailable", "任务存储不可用", status_code=503)
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics_endpoint(
        request: Request,
        _principal: Principal = Depends(require_principal),
    ) -> Response:
        metrics = getattr(request.app.state, "metrics", None)
        if metrics is None:
            raise AppError("service_unavailable", "指标未就绪", status_code=503)
        execution = getattr(request.app.state, "execution", None)
        if execution is not None:
            try:
                metrics.set_task_counts(execution.task_status_counts(_principal))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "event=metrics_task_counts_error error_type=%s",
                    type(exc).__name__,
                )
                metrics.clear_task_counts()
        return Response(content=metrics.export(), media_type=CONTENT_TYPE)

    return app


app = create_app()
