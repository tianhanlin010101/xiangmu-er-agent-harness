"""静态 API Key 鉴权。租户/店铺/操作人来自配置，不从请求体读取。"""

from __future__ import annotations

import hmac
from dataclasses import dataclass

from fastapi import Request

from agent_app.api.errors import AppError


@dataclass(frozen=True)
class Principal:
    """用途：当前请求身份。输入：配置。输出：租户、店铺、操作人。"""

    tenant_id: str
    store_id: str
    operator_id: str


def _configured_key(settings) -> str:
    raw = getattr(settings, "api_key", None)
    if raw is None:
        return ""
    if hasattr(raw, "get_secret_value"):
        return str(raw.get_secret_value() or "").strip()
    return str(raw).strip()


def _keys_match(provided: str, expected: str) -> bool:
    if not expected:
        return False
    left = provided.encode("utf-8")
    right = expected.encode("utf-8")
    if len(left) != len(right):
        hmac.compare_digest(right, right)
        return False
    return hmac.compare_digest(left, right)


def require_principal(request: Request) -> Principal:
    """用途：校验 X-API-Key 并构造 Principal。失败抛 AppError 401。"""
    settings = request.app.state.settings
    expected = _configured_key(settings)
    provided = request.headers.get("x-api-key") or ""
    if not _keys_match(provided, expected):
        raise AppError("unauthorized", "未授权", status_code=401)
    return Principal(
        tenant_id=str(getattr(settings, "api_tenant_id", "demo") or "demo"),
        store_id=str(getattr(settings, "api_store_id", "store-1") or "store-1"),
        operator_id=str(getattr(settings, "api_operator_id", "api") or "api"),
    )
