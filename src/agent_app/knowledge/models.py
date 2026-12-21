"""知识库、规则、文档、切片的数据类。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from uuid import UUID

DEFAULT_SEPARATORS = ["\n\n", "\n", "。", "！", "？", "；", ""]
DEFAULT_HEADING_LEVELS = [2, 3]


@dataclass(frozen=True)
class KnowledgeBase:
    knowledge_base_id: UUID
    tenant_id: str
    store_id: str
    name: str
    description: str = ""
    status: str = "active"
    created_at: datetime | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True)
class ChunkRule:
    rule_id: UUID
    knowledge_base_id: UUID
    mode: str = "default"
    chunk_size: int = 500
    min_chunk_size: int = 100
    max_chunk_size: int = 1000
    chunk_overlap: int = 60
    max_overlap_ratio: float = 0.5
    separators: list[str] = field(default_factory=lambda: list(DEFAULT_SEPARATORS))
    heading_levels: list[int] = field(default_factory=lambda: list(DEFAULT_HEADING_LEVELS))
    keep_separator: bool = True
    table_policy: str = "keep"
    code_block_policy: str = "keep"
    trim_whitespace: bool = True
    updated_by: str = ""
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def snapshot(self) -> dict:
        return {
            "mode": self.mode,
            "chunk_size": self.chunk_size,
            "min_chunk_size": self.min_chunk_size,
            "max_chunk_size": self.max_chunk_size,
            "chunk_overlap": self.chunk_overlap,
            "max_overlap_ratio": self.max_overlap_ratio,
            "separators": list(self.separators),
            "heading_levels": list(self.heading_levels),
            "keep_separator": self.keep_separator,
            "table_policy": self.table_policy,
            "code_block_policy": self.code_block_policy,
            "trim_whitespace": self.trim_whitespace,
        }


@dataclass(frozen=True)
class Document:
    document_id: UUID
    knowledge_base_id: UUID
    tenant_id: str
    store_id: str
    title: str
    source_uri: str
    uploaded_by: str
    content_hash: str
    doc_key: str = ""
    version_label: str = ""
    uploaded_at: datetime | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    lifecycle_status: str = "active"
    disabled_at: datetime | None = None
    disabled_by: str = ""
    disabled_reason: str = ""
    deleted_at: datetime | None = None
    deleted_by: str = ""
    deleted_reason: str = ""
    metadata: dict = field(default_factory=dict)
    updated_at: datetime | None = None


@dataclass(frozen=True)
class Chunk:
    chunk_id: UUID
    knowledge_base_id: UUID
    document_id: UUID
    rule_id: UUID
    chunk_index: int
    heading: str
    heading_path: list[str]
    content: str
    char_count: int
    content_hash: str
    tenant_id: str = ""
    store_id: str = ""
    rule_snapshot: dict = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)
    token_count: int | None = None
    vector_status: str = "skipped"
    created_at: datetime | None = None


@dataclass
class ChunkDraft:
    """切块结果，入库前尚未分配 chunk_id。"""

    heading: str
    heading_path: list[str]
    content: str
    metadata: dict
    source_start_line: int = 0
    source_end_line: int = 0


KB_JOB_TYPES = ("ingest", "index")
KB_JOB_STATUSES = ("pending", "running", "succeeded", "failed")


@dataclass(frozen=True)
class KbJob:
    """知识库异步任务（队列行，不含文件正文）。"""

    job_id: UUID
    job_type: str
    payload: dict
    status: str = "pending"
    knowledge_base_id: UUID | None = None
    attempts: int = 0
    max_attempts: int = 3
    owner: str = ""
    lease_expires_at: datetime | None = None
    error: str = ""
    created_by: str = ""
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
