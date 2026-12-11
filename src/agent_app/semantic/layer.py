"""装配 SemanticLayer：YAML + 执行器。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from agent_app.config import Settings
from agent_app.semantic.executor import NullRunner, PgRunner, QueryRunner
from agent_app.semantic.loader import load_metrics
from agent_app.semantic.models import Metric, MetricCandidate
from agent_app.semantic.registry import MetricRegistry

_LOG = logging.getLogger("agent_app.semantic")

PACKAGE_METRICS = Path(__file__).with_name("metrics")
PROJECT_ROOT = Path(__file__).resolve().parents[3]


@dataclass
class SemanticLayer:
    """用途：查口径 + 跑认证 SQL。输入：registry + runner。"""

    registry: MetricRegistry
    runner: QueryRunner

    def all(self) -> list[Metric]:
        return self.registry.all()

    def get(self, metric_id: str) -> Metric | None:
        return self.registry.get(metric_id)

    def find(self, text: str) -> list[MetricCandidate]:
        return self.registry.find(text)


def metrics_dir(settings: Settings) -> Path:
    raw = settings.semantic_dir.strip()
    if not raw:
        return PACKAGE_METRICS
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def build_semantic_layer(
    settings: Settings,
    *,
    runner: QueryRunner | None = None,
) -> SemanticLayer:
    """用途：启动时构造。输入：Settings；测试可注入 FakeRunner。输出：SemanticLayer。"""
    if not settings.semantic_enabled:
        return SemanticLayer(MetricRegistry([]), NullRunner())
    registry = MetricRegistry(load_metrics(metrics_dir(settings)))
    if runner is not None:
        return SemanticLayer(registry, runner)
    dsn = settings.postgres_dsn.strip()
    if not dsn:
        return SemanticLayer(registry, NullRunner())
    try:
        return SemanticLayer(registry, PgRunner(dsn))
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("语义层数据库不可用（%s），metric_query 将失败", exc)
        return SemanticLayer(registry, NullRunner())
