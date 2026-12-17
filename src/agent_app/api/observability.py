"""Prometheus 指标。不在模块导入时注册到默认 registry。"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

from agent_app.tasks.models import TASK_STATUSES

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_NAN = float("nan")
_EXEC_OUTCOMES = ("completed", "waiting", "failed")
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
EXECUTION_DURATION_BUCKETS = (
    0.1,
    0.25,
    0.5,
    1,
    2,
    3,
    5,
    8,
    10,
    15,
    20,
    30,
    45,
    60,
    90,
    120,
    180,
    300,
)


class ApiMetrics:
    """用途：每个应用一份指标。输入：可选 registry。输出：计数/直方图/导出文本。"""

    def __init__(self, registry: CollectorRegistry | None = None) -> None:
        self.registry = registry or CollectorRegistry()
        self.http_requests = Counter(
            "agent_http_requests_total",
            "HTTP 请求数",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "agent_http_request_duration_seconds",
            "HTTP 耗时",
            ["method", "route"],
            buckets=HTTP_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.tasks_accepted = Counter(
            "agent_tasks_accepted_total",
            "受理的任务数",
            registry=self.registry,
        )
        self.executions = Counter(
            "agent_task_executions_total",
            "任务执行轮次结果",
            ["outcome"],
            registry=self.registry,
        )
        self.execution_duration = Histogram(
            "agent_task_execution_duration_seconds",
            "一次执行耗时",
            buckets=EXECUTION_DURATION_BUCKETS,
            registry=self.registry,
        )
        self.reaper_leases = Counter(
            "agent_reaper_leases_total",
            "清理器回收过期租约数",
            registry=self.registry,
        )
        self.reaper_waiting = Counter(
            "agent_reaper_waiting_total",
            "清理器过期 waiting 数",
            registry=self.registry,
        )
        self.reaper_idempotency = Counter(
            "agent_reaper_idempotency_total",
            "清理器删除过期幂等记录数",
            registry=self.registry,
        )
        self.idempotency = Counter(
            "agent_idempotency_total",
            "幂等结果",
            ["result"],
            registry=self.registry,
        )
        self.in_flight = Gauge(
            "agent_task_executions_in_flight",
            "当前正在执行的 worker run 数",
            registry=self.registry,
        )
        self.tasks_by_status = Gauge(
            "agent_tasks_by_status",
            "当前任务数（按状态）",
            ["status"],
            registry=self.registry,
        )
        self.heartbeat_errors = Counter(
            "agent_task_heartbeat_errors_total",
            "心跳续租异常次数",
            ["error_type"],
            registry=self.registry,
        )
        self.heartbeat_misses = Counter(
            "agent_task_heartbeat_miss_total",
            "心跳因 owner/status 不匹配退出次数",
            registry=self.registry,
        )
        for status in TASK_STATUSES:
            self.tasks_by_status.labels(status=status).set(0)

    def observe_http(self, method: str, route: str, status: int, seconds: float) -> None:
        self.http_requests.labels(method=method, route=route, status=str(status)).inc()
        self.http_duration.labels(method=method, route=route).observe(seconds)

    def accept_task(self) -> None:
        self.tasks_accepted.inc()

    def start_execution(self) -> None:
        self.in_flight.inc()

    def finish_execution(self, outcome: str, seconds: float) -> None:
        label = outcome if outcome in _EXEC_OUTCOMES else "failed"
        self.executions.labels(outcome=label).inc()
        self.execution_duration.observe(seconds)
        self.in_flight.dec()

    def set_task_counts(self, counts: dict[str, int]) -> None:
        for status in TASK_STATUSES:
            self.tasks_by_status.labels(status=status).set(int(counts.get(status, 0)))

    def clear_task_counts(self) -> None:
        for status in TASK_STATUSES:
            self.tasks_by_status.labels(status=status).set(_NAN)

    def reaper(self, leases: int, waiting: int, idem: int) -> None:
        if leases:
            self.reaper_leases.inc(leases)
        if waiting:
            self.reaper_waiting.inc(waiting)
        if idem:
            self.reaper_idempotency.inc(idem)

    def idem(self, result: str) -> None:
        self.idempotency.labels(result=result).inc()

    def heartbeat_error(self, error_type: str) -> None:
        self.heartbeat_errors.labels(error_type=error_type).inc()

    def heartbeat_miss(self) -> None:
        self.heartbeat_misses.inc()

    def export(self) -> bytes:
        return generate_latest(self.registry)
