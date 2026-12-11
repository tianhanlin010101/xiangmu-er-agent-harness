"""内存指标注册表。"""

from __future__ import annotations

from agent_app.semantic.models import Metric, MetricCandidate
from agent_app.semantic.resolver import find_metrics


class MetricRegistry:
    """用途：all / get / find。输入：已加载的 Metric 列表。"""

    def __init__(self, metrics: list[Metric]) -> None:
        self._metrics = list(metrics)
        self._by_id = {item.id: item for item in metrics}

    def all(self) -> list[Metric]:
        return list(self._metrics)

    def get(self, metric_id: str) -> Metric | None:
        return self._by_id.get(metric_id)

    def find(self, text: str) -> list[MetricCandidate]:
        return find_metrics(self._metrics, text)
