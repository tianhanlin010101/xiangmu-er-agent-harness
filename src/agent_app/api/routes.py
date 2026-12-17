"""业务 HTTP 路由。薄封装：鉴权、调 ExecutionService、返回 TaskView。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from agent_app.api.errors import AppError
from agent_app.api.execution import ExecutionService
from agent_app.api.schemas import (
    ChatRequest,
    ResumeRequest,
    TaskListView,
    TaskView,
    decode_cursor,
    encode_cursor,
    parse_idempotency_key,
    parse_status_filter,
    task_to_view,
)
from agent_app.api.security import Principal, require_principal

router = APIRouter()


def get_execution(request: Request) -> ExecutionService:
    return request.app.state.execution


def require_idempotency_key(request: Request) -> str:
    parsed = parse_idempotency_key(request.headers.get("idempotency-key"))
    if not parsed:
        raise AppError(
            "validation_error",
            "请求参数不合法",
            status_code=422,
            details=[
                {
                    "loc": ["header", "Idempotency-Key"],
                    "msg": "必须为 1–128 位字母、数字、点、下划线或短横线",
                    "type": "value_error",
                }
            ],
        )
    return parsed


@router.post("/v1/chat", status_code=202)
def chat(
    body: ChatRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
    execution: ExecutionService = Depends(get_execution),
    idem_key: str = Depends(require_idempotency_key),
) -> TaskView:
    task = execution.submit_chat(
        principal,
        str(getattr(request.state, "request_id", "") or ""),
        body.question,
        body.session_id,
        idem_key,
    )
    return task_to_view(task)


@router.get("/v1/tasks")
def list_tasks(
    session_id: str,
    status: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = None,
    principal: Principal = Depends(require_principal),
    execution: ExecutionService = Depends(get_execution),
) -> TaskListView:
    session = (session_id or "").strip()
    if not session or len(session) > 128:
        raise AppError(
            "validation_error",
            "请求参数不合法",
            status_code=422,
            details=[{"loc": ["query", "session_id"], "msg": "必填且长度 1–128", "type": "value_error"}],
        )
    statuses = parse_status_filter(status)
    if statuses == ():
        raise AppError(
            "validation_error",
            "请求参数不合法",
            status_code=422,
            details=[{"loc": ["query", "status"], "msg": "非法状态", "type": "value_error"}],
        )
    decoded = None
    if cursor:
        decoded = decode_cursor(cursor)
        if decoded is None:
            raise AppError(
                "validation_error",
                "请求参数不合法",
                status_code=422,
                details=[{"loc": ["query", "cursor"], "msg": "非法 cursor", "type": "value_error"}],
            )
    items, nxt = execution.list_tasks(
        principal, session, statuses=statuses, limit=limit, cursor=decoded
    )
    next_cursor = None
    if nxt is not None:
        next_cursor = encode_cursor(nxt[0], nxt[1])
    return TaskListView(items=[task_to_view(item) for item in items], next_cursor=next_cursor)


@router.get("/v1/tasks/{task_id}")
def get_task(
    task_id: str,
    principal: Principal = Depends(require_principal),
    execution: ExecutionService = Depends(get_execution),
) -> TaskView:
    return task_to_view(execution.get_task(principal, task_id))


@router.post("/v1/tasks/{task_id}/resume", status_code=202)
def resume(
    task_id: str,
    body: ResumeRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
    execution: ExecutionService = Depends(get_execution),
    idem_key: str = Depends(require_idempotency_key),
) -> TaskView:
    task = execution.submit_resume(
        principal,
        str(getattr(request.state, "request_id", "") or ""),
        task_id,
        body.choice,
        idem_key,
    )
    return task_to_view(task)


@router.post("/v1/tasks/{task_id}/cancel", status_code=200)
def cancel(
    task_id: str,
    principal: Principal = Depends(require_principal),
    execution: ExecutionService = Depends(get_execution),
) -> TaskView:
    return task_to_view(execution.cancel(principal, task_id))
