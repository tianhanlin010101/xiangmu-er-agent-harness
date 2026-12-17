"""任务行模型。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

TASK_STATUSES = (
    "running",
    "waiting",
    "completed",
    "cancelled",
    "failed",
    "expired",
)
ACTIVE_STATUSES = ("running", "waiting")


@dataclass(frozen=True)
class Task:
    """用途：agent_task 一行。输入：TaskStore。输出：只读任务快照。"""

    task_id: str
    session_id: str
    tenant_id: str
    store_id: str
    thread_id: str
    status: str
    question: str
    answer: str = ""
    interrupt_payload: dict | None = None
    error: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None
    owner: str = ""
    lease_expires_at: datetime | None = None
    heartbeat_at: datetime | None = None
    waiting_expires_at: datetime | None = None


@dataclass(frozen=True)
class IdempotencyRecord:
    """用途：写接口幂等行。"""

    tenant_id: str
    store_id: str
    operator_id: str
    endpoint: str
    idem_key: str
    request_hash: str
    task_id: str
    created_at: datetime
    expires_at: datetime
