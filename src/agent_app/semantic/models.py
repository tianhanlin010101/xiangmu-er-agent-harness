"""指标数据结构。不连库、不执行 SQL。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

OrderScope = Literal["created", "paid", "shipped", "signed", "confirmed"]
RefundPolicy = Literal["deduct", "ignore", "proportional"]
MetricStatus = Literal["draft", "certified", "deprecated"]


class Provenance(BaseModel):
    """用途：出处。输入：YAML provenance。输出：确认人/表名。"""

    source_sql: str | None = None
    source_tables: list[str] = Field(default_factory=list)
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    notes: str = ""

    @field_validator("confirmed_at", mode="before")
    @classmethod
    def _date_to_datetime(cls, value):
        if isinstance(value, datetime) or value is None:
            return value
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day)
        return value


class Metric(BaseModel):
    """用途：一份认证指标。输入：YAML。输出：供匹配和执行的定义。"""

    id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    definition: str
    status: MetricStatus
    owner: str
    version: int = 1
    order_scope: OrderScope
    time_field: str
    refund_policy: RefundPolicy
    includes_shipping: bool = False
    includes_tax: bool = False
    sql: str
    dimensions: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    provenance: Provenance


class MetricCandidate(BaseModel):
    """用途：find_metric 的一条候选。输入：Metric + 匹配分。输出：给模型看的口径差异。"""

    metric_id: str
    name: str
    definition: str
    difference: str
    status: str
    owner: str
    score: float = 1.0
