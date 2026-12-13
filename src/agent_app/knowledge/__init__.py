"""知识库切片入库：规则、解析、切块、PostgreSQL；向量索引独立于上传。"""

from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.ingestion import (
    IngestResult,
    Ingestor,
    format_batch_summary,
    format_ingest_result,
)
from agent_app.knowledge.models import Chunk, ChunkDraft, ChunkRule, Document, KnowledgeBase

__all__ = [
    "Chunk",
    "ChunkDraft",
    "ChunkRule",
    "Document",
    "IngestResult",
    "Ingestor",
    "KnowledgeBase",
    "build_ingestor",
    "format_batch_summary",
    "format_ingest_result",
]
