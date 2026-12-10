"""工具返回信封。模型主要看 summary。"""

from typing import Literal

from pydantic import BaseModel, Field


class Ref(BaseModel):
    kind: Literal["order", "sku", "report"]
    id: str
    label: str
    url: str | None = None


class ToolResult(BaseModel):
    ok: bool = True
    summary: str
    data: dict | list[dict] | None = None
    refs: list[Ref] = Field(default_factory=list)
    total: int | None = None
    truncated: bool = False
    error: str | None = None
