"""统一 HTTP 错误响应。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("agent_app.api")


class AppError(Exception):
    """用途：业务错误。输入：code、message、状态码、details。输出：由处理器转成统一 JSON。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        details=None,
    ) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details
        super().__init__(message)


def _request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    if rid:
        return str(rid)
    return uuid.uuid4().hex


def _jsonable_details(details):
    if details is None:
        return None
    try:
        return jsonable_encoder(details)
    except Exception as exc:  # noqa: BLE001
        logger.warning("错误详情无法序列化：%s", type(exc).__name__)
        return None


def error_response(
    status_code: int,
    code: str,
    message: str,
    request_id: str,
    details=None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    """用途：拼统一错误信封。输出：带 X-Request-Id 的 JSONResponse。"""
    merged: dict[str, str] = {}
    if headers:
        for key, value in dict(headers).items():
            if str(key).lower() == "x-request-id":
                continue
            merged[str(key)] = value
    merged["X-Request-Id"] = request_id
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": message,
                "details": _jsonable_details(details),
                "request_id": request_id,
            }
        },
        headers=merged,
    )


def _http_code(status_code: int) -> str:
    if status_code == 404:
        return "not_found"
    if status_code == 405:
        return "method_not_allowed"
    return "http_error"


def _validation_details(exc: RequestValidationError) -> list[dict]:
    details: list[dict] = []
    for err in exc.errors():
        details.append(
            {
                "loc": list(err.get("loc") or []),
                "msg": err.get("msg"),
                "type": err.get("type"),
            }
        )
    return details


def register_error_handlers(app: FastAPI) -> None:
    """用途：给 FastAPI 挂统一异常处理器。输入：app。输出：无。"""

    @app.exception_handler(AppError)
    def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            exc.status_code,
            exc.code,
            exc.message,
            _request_id(request),
            exc.details,
        )

    @app.exception_handler(RequestValidationError)
    def handle_validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(
            422,
            "validation_error",
            "请求参数不合法",
            _request_id(request),
            _validation_details(exc),
        )

    @app.exception_handler(StarletteHTTPException)
    def handle_http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        message = exc.detail if isinstance(exc.detail, str) else "请求无法完成"
        return error_response(
            exc.status_code,
            _http_code(exc.status_code),
            message,
            _request_id(request),
            None,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    def handle_uncaught(request: Request, exc: Exception) -> JSONResponse:
        request_id = _request_id(request)
        logger.exception("未捕获异常 request_id=%s", request_id)
        return error_response(500, "internal_error", "服务器内部错误", request_id, None)
