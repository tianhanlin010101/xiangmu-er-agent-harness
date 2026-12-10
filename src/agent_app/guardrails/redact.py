"""PII 脱敏。工具出口与日志出口共用。"""

import re
from typing import Any

from agent_app.tools.result import ToolResult

_PHONE = re.compile(r"(?<!\d)(1[3-9]\d)(\d{4})(\d{4})(?!\d)")
_RECIPIENT_KEYS = {"recipient", "receiver", "收件人", "buyer_name", "name"}
_ADDRESS_KEYS = {"address", "addr", "收货地址"}
_PHONE_KEYS = {"phone", "mobile", "tel", "买家手机", "phone_masked"}


def redact_phone(text: str) -> str:
    return _PHONE.sub(r"\1****\3", text)


def redact_recipient(name: str) -> str:
    name = name.strip()
    if not name:
        return name
    return name[0] + ("*" * max(len(name) - 1, 1))


def redact_address(address: str) -> str:
    for mark in ("区", "县", "市"):
        idx = address.find(mark)
        if idx != -1:
            return address[: idx + 1]
    return address[:6] if len(address) > 6 else address


def _redact_value(key: str, value: Any) -> Any:
    if isinstance(value, str):
        lowered = key.lower()
        if any(token in lowered for token in _PHONE_KEYS) or _PHONE.search(value):
            return redact_phone(value)
        if any(token in lowered for token in _RECIPIENT_KEYS):
            return redact_recipient(value)
        if any(token in lowered for token in _ADDRESS_KEYS):
            return redact_address(value)
        return redact_phone(value)
    if isinstance(value, dict):
        return redact_obj(value)
    if isinstance(value, list):
        return [redact_obj(item) if isinstance(item, dict) else _redact_value(key, item) for item in value]
    return value


def redact_obj(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {key: _redact_value(str(key), value) for key, value in payload.items()}
    if isinstance(payload, list):
        return [redact_obj(item) for item in payload]
    if isinstance(payload, str):
        return redact_phone(payload)
    return payload


def redact_result(result: ToolResult) -> ToolResult:
    return result.model_copy(
        update={
            "summary": redact_phone(result.summary),
            "data": redact_obj(result.data) if result.data is not None else None,
            "error": redact_phone(result.error) if result.error else None,
        }
    )


def redact_text(text: str) -> str:
    return redact_phone(text)
