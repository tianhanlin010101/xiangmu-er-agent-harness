"""HTTP 请求/响应模型。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from agent_app.tasks.models import TASK_STATUSES, Task

_FAILED_MESSAGE = "任务执行失败"
_IDEM_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
TaskStatus = Literal["running", "waiting", "completed", "cancelled", "failed", "expired"]


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str
    session_id: str | None = None

    @field_validator("question")
    @classmethod
    def _question(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("question 不能为空")
        return text

    @field_validator("session_id")
    @classmethod
    def _session(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = value.strip()
        if not text:
            raise ValueError("session_id 不能为空")
        if len(text) > 128:
            raise ValueError("session_id 长度必须在 1–128")
        return text


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    choice: str

    @field_validator("choice")
    @classmethod
    def _choice(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("choice 不能为空")
        return text


class TaskView(BaseModel):
    task_id: str
    session_id: str
    status: TaskStatus
    question: str
    answer: str | None
    interrupt: dict | None
    error: str | None
    created_at: datetime | None
    updated_at: datetime | None
    completed_at: datetime | None
    waiting_expires_at: datetime | None = None


class TaskListView(BaseModel):
    items: list[TaskView]
    next_cursor: str | None


def task_to_view(task: Task) -> TaskView:
    """用途：任务行转对外快照。failed 不回传原始异常。"""
    status = task.status
    return TaskView(
        task_id=task.task_id,
        session_id=task.session_id,
        status=status,  # type: ignore[arg-type]
        question=task.question,
        answer=task.answer if status == "completed" else None,
        interrupt=task.interrupt_payload if status == "waiting" else None,
        error=_FAILED_MESSAGE if status == "failed" else None,
        created_at=task.created_at,
        updated_at=task.updated_at,
        completed_at=task.completed_at,
        waiting_expires_at=task.waiting_expires_at if status == "waiting" else None,
    )


def parse_idempotency_key(value: str | None) -> str | None:
    """用途：校验 Idempotency-Key。空返回 None；非法由调用方变 422。"""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if not _IDEM_RE.fullmatch(text):
        return ""
    return text


def request_hash(payload: dict) -> str:
    """用途：规范化请求内容后算 SHA-256。"""
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def encode_cursor(created_at: datetime, task_id: str) -> str:
    raw = json.dumps(
        {"t": created_at.isoformat(), "id": task_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(token: str) -> tuple[datetime, str] | None:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return None
        stamp = data.get("t")
        task_id = data.get("id")
        if not isinstance(stamp, str) or not isinstance(task_id, str) or not task_id:
            return None
        return datetime.fromisoformat(stamp), task_id
    except (
        KeyError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
        OSError,
        UnicodeDecodeError,
        binascii.Error,
    ):
        return None


def parse_status_filter(value: str | None) -> tuple[str, ...] | None:
    if value is None or value == "":
        return None
    if value not in TASK_STATUSES:
        return ()
    return (value,)
