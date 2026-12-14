"""知识库检索工具。只负责何时调用 HybridRetriever，不拼 prompt。"""

from __future__ import annotations

import json
from uuid import UUID

from langchain_core.tools import BaseTool, tool

EMPTY = "知识库没有找到相关内容。"


def make_kb_tool(retriever, kb_ids: list[UUID]) -> BaseTool:
    @tool
    def kb_search(query: str) -> str:
        """按关键词和语义查店铺知识库。query 用用户原话，例如“退款多久到账”。"""
        hits = retriever.search(
            query=query, knowledge_base_ids=kb_ids, limit=5
        )
        if not hits:
            return EMPTY
        payload = [
            {
                "chunk_id": str(hit.chunk_id),
                "heading": hit.heading,
                "content": hit.content,
                "score": hit.score,
            }
            for hit in hits
        ]
        return json.dumps(payload, ensure_ascii=False)

    return kb_search
