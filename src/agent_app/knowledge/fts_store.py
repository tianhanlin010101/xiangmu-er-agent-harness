"""PostgreSQL 全文检索。倒排交给 tsvector GIN，本模块只写 tokens 和查。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from agent_app.config import Settings
from agent_app.knowledge.tokenizer import (
    build_tsquery,
    configure_tokenizer,
    tokenize_for_index,
    tokenize_for_query,
    tokenizer_version,
)


@dataclass(frozen=True)
class FtsHit:
    chunk_id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    heading: str
    content: str
    score: float
    rank: int


@dataclass
class FtsStats:
    total: int = 0
    current: int = 0
    pending: int = 0
    empty: int = 0


class PgFtsStore:
    def __init__(self, db, settings: Settings) -> None:
        self.db = db
        self.settings = settings

    def stats(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
    ) -> FtsStats:
        version = tokenizer_version(self.settings)
        sql = """
            SELECT
              count(*) AS total,
              count(*) FILTER (WHERE tokenizer_version = %s) AS current,
              count(*) FILTER (WHERE tokenizer_version <> %s) AS pending,
              count(*) FILTER (WHERE content_tokens = '') AS empty
            FROM kb_chunk
            WHERE 1=1
        """
        params: list = [version, version]
        sql, params = _append_scope(
            sql, params, knowledge_base_id=knowledge_base_id, document_id=document_id
        )
        with self.db.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return FtsStats(
            total=int(row["total"] if row else 0),
            current=int(row["current"] if row else 0),
            pending=int(row["pending"] if row else 0),
            empty=int(row["empty"] if row else 0),
        )

    def reset_versions(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
    ) -> int:
        sql = "UPDATE kb_chunk SET tokenizer_version = '' WHERE 1=1"
        params: list = []
        sql, params = _append_scope(
            sql, params, knowledge_base_id=knowledge_base_id, document_id=document_id
        )
        with self.db.connection() as conn:
            updated = conn.execute(sql, params)
            conn.commit()
        return int(updated.rowcount or 0)

    def backfill(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
        limit: int = 1000,
    ) -> int:
        configure_tokenizer(self.settings)
        version = tokenizer_version(self.settings)
        remaining = max(0, limit)
        done = 0
        batch_size = self.settings.fts_batch_size
        while remaining > 0:
            rows = self._claim(
                min(batch_size, remaining),
                version=version,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )
            if not rows:
                break
            payload = []
            for row in rows:
                tokens = tokenize_for_index(
                    title=row.get("document_title") or "",
                    heading_path=list(row.get("heading_path") or []),
                    content=row.get("content") or "",
                )
                payload.append((tokens, version, row["chunk_id"]))
            with self.db.connection() as conn:
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        UPDATE kb_chunk
                        SET content_tokens = %s, tokenizer_version = %s
                        WHERE chunk_id = %s
                        """,
                        payload,
                    )
                conn.commit()
            done += len(payload)
            remaining -= len(payload)
            if len(rows) < min(batch_size, remaining + len(payload)):
                break
        return done

    def search(
        self,
        *,
        query: str,
        knowledge_base_ids: list[UUID] | None = None,
        limit: int = 20,
        mode: str = "or",
        today: date | None = None,
    ) -> list[FtsHit]:
        configure_tokenizer(self.settings)
        tokens = tokenize_for_query(query)
        tsq = build_tsquery(tokens, mode=mode)
        if not tsq:
            return []
        if knowledge_base_ids is not None and not knowledge_base_ids:
            return []
        day = today or date.today()
        sql = """
            SELECT c.chunk_id, c.document_id, c.knowledge_base_id, c.heading, c.content,
                   ts_rank_cd(c.fts, q.tsq) AS score
            FROM kb_chunk c
            JOIN kb_document d ON d.document_id = c.document_id
            CROSS JOIN (SELECT to_tsquery('simple', %s) AS tsq) q
            WHERE c.fts @@ q.tsq
              AND d.lifecycle_status = 'active'
              AND (d.effective_from IS NULL OR d.effective_from <= %s)
              AND (d.effective_to IS NULL OR d.effective_to >= %s)
        """
        params: list = [tsq, day, day]
        if knowledge_base_ids is not None:
            sql += " AND c.knowledge_base_id = ANY(%s::uuid[])"
            params.append(list(knowledge_base_ids))
        sql += " ORDER BY score DESC, c.chunk_index LIMIT %s"
        params.append(limit)
        with self.db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        hits: list[FtsHit] = []
        for index, row in enumerate(rows, start=1):
            hits.append(
                FtsHit(
                    chunk_id=row["chunk_id"],
                    document_id=row["document_id"],
                    knowledge_base_id=row["knowledge_base_id"],
                    heading=row["heading"] or "",
                    content=row["content"] or "",
                    score=float(row["score"] or 0),
                    rank=index,
                )
            )
        return hits

    def _claim(
        self,
        limit: int,
        *,
        version: str,
        knowledge_base_id: UUID | None,
        document_id: UUID | None,
    ) -> list[dict]:
        sql = """
            SELECT c.chunk_id, c.content, c.heading_path, d.title AS document_title
            FROM kb_chunk c
            JOIN kb_document d ON d.document_id = c.document_id
            WHERE c.tokenizer_version <> %s
        """
        params: list = [version]
        if knowledge_base_id is not None:
            sql += " AND c.knowledge_base_id = %s"
            params.append(knowledge_base_id)
        if document_id is not None:
            sql += " AND c.document_id = %s"
            params.append(document_id)
        sql += " ORDER BY c.created_at, c.chunk_index LIMIT %s"
        params.append(limit)
        with self.db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]


def format_fts_stats(stats: FtsStats) -> str:
    return (
        f"total {stats.total} / current {stats.current} / "
        f"pending {stats.pending} / empty {stats.empty}"
    )


def _append_scope(
    sql: str,
    params: list,
    *,
    knowledge_base_id: UUID | None,
    document_id: UUID | None,
) -> tuple[str, list]:
    if knowledge_base_id is not None:
        sql += " AND knowledge_base_id = %s"
        params.append(knowledge_base_id)
    if document_id is not None:
        sql += " AND document_id = %s"
        params.append(document_id)
    return sql, params
