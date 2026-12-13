"""按一次上传写入切片。不做替换、不比较旧切片。"""

from __future__ import annotations

from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from agent_app.knowledge.models import Chunk, ChunkDraft, ChunkRule
from agent_app.knowledge.validation import content_sha256


class PgChunkStore:
    def __init__(self, db) -> None:
        self._db = db

    def list_for_document(self, document_id: UUID) -> list[Chunk]:
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM kb_chunk
                WHERE document_id = %s
                ORDER BY chunk_index
                """,
                (document_id,),
            ).fetchall()
        return [_row_to_chunk(row) for row in rows]

    def insert(
        self,
        conn,
        *,
        knowledge_base_id: UUID,
        document_id: UUID,
        rule: ChunkRule,
        tenant_id: str,
        store_id: str,
        drafts: list[ChunkDraft],
        vector_status: str = "skipped",
    ) -> list[Chunk]:
        snapshot = Jsonb(rule.snapshot())
        saved: list[Chunk] = []
        for index, draft in enumerate(drafts, start=1):
            digest = content_sha256(draft.content)
            row = conn.execute(
                """
                INSERT INTO kb_chunk (
                    chunk_id, knowledge_base_id, document_id, rule_id, rule_snapshot,
                    tenant_id, store_id, chunk_index, heading, heading_path, content,
                    char_count, content_hash, metadata, vector_status
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                RETURNING *
                """,
                (
                    uuid4(),
                    knowledge_base_id,
                    document_id,
                    rule.rule_id,
                    snapshot,
                    tenant_id,
                    store_id,
                    index,
                    draft.heading,
                    Jsonb(list(draft.heading_path)),
                    draft.content,
                    len(draft.content),
                    digest,
                    Jsonb(draft.metadata),
                    vector_status,
                ),
            ).fetchone()
            saved.append(_row_to_chunk(row))
        return saved


def _row_to_chunk(row) -> Chunk:
    return Chunk(
        chunk_id=row["chunk_id"],
        knowledge_base_id=row["knowledge_base_id"],
        document_id=row["document_id"],
        rule_id=row["rule_id"],
        chunk_index=row["chunk_index"],
        heading=row["heading"],
        heading_path=list(row["heading_path"] or []),
        content=row["content"],
        char_count=row["char_count"],
        content_hash=row["content_hash"],
        tenant_id=row["tenant_id"] if "tenant_id" in row else "",
        store_id=row["store_id"] if "store_id" in row else "",
        rule_snapshot=dict(row["rule_snapshot"] or {}) if "rule_snapshot" in row else {},
        metadata=dict(row["metadata"] or {}),
        token_count=row.get("token_count"),
        vector_status=row["vector_status"],
        created_at=row.get("created_at"),
    )
