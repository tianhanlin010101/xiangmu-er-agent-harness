"""从 YAML 加载 Metric，启动时校验。"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from agent_app.semantic.models import Metric

ID_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
SELECT_PREFIX = re.compile(r"^select\b", re.I)


def load_metrics(folder: Path) -> list[Metric]:
    """用途：读目录下全部 yaml。输入：目录。输出：Metric 列表；非法则 ValueError。"""
    if not folder.is_dir():
        raise ValueError(f"找不到指标目录：{folder}")
    files = sorted(folder.glob("*.yaml")) + sorted(folder.glob("*.yml"))
    if not files:
        raise ValueError(f"指标目录为空：{folder}")
    metrics: list[Metric] = []
    seen: set[str] = set()
    for path in files:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"{path.name} 不是一份指标对象")
        metric = _validate(Metric.model_validate(raw), source=path.name)
        if metric.id in seen:
            raise ValueError(f"重复指标 id：{metric.id}")
        seen.add(metric.id)
        metrics.append(metric)
    return metrics


def _validate(metric: Metric, *, source: str) -> Metric:
    if not ID_RE.match(metric.id):
        raise ValueError(f"{source}: id 格式应为 kind.topic，收到 {metric.id}")
    if metric.status == "certified":
        if not metric.owner.strip():
            raise ValueError(f"{source}: certified 指标必须有 owner")
        if not metric.provenance.confirmed_by:
            raise ValueError(f"{source}: certified 指标必须有 provenance.confirmed_by")
        if metric.provenance.confirmed_at is None:
            raise ValueError(f"{source}: certified 指标必须有 provenance.confirmed_at")
    sql = metric.sql.strip().rstrip(";").strip()
    if not SELECT_PREFIX.match(sql):
        raise ValueError(f"{source}: sql 必须以 SELECT 开头")
    if ";" in sql:
        raise ValueError(f"{source}: sql 只能有一条语句")
    if "%(tenant_id)s" not in sql or "%(store_id)s" not in sql:
        raise ValueError(f"{source}: sql 必须包含 %(tenant_id)s 和 %(store_id)s")
    return metric.model_copy(update={"sql": sql})
