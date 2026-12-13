"""把 pending 切片写成 Weaviate 对象。独立于上传事务。"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from agent_app.config import Settings
from agent_app.knowledge.embeddings import embedding_text
from agent_app.knowledge.exceptions import EmbeddingError, WeaviateUnavailable

OVERSIZE_PREFIX = "输入超过"
ERROR_LIMIT = 500


@dataclass
class IndexStats:
    pending: int = 0
    indexing: int = 0
    ready: int = 0
    failed: int = 0
    skipped: int = 0

    @property
    def total(self) -> int:
        return self.pending + self.indexing + self.ready + self.failed + self.skipped


@dataclass
class IndexResult:
    claimed: int = 0
    ready: int = 0
    failed: int = 0
    recovered: int = 0
    dry_run: bool = False
    stopped_reason: str = ""


class ChunkIndexer:
    def __init__(self, db, settings: Settings, embedder=None, weaviate=None) -> None:
        self.db = db
        self.settings = settings
        self.embedder = embedder
        self.weaviate = weaviate

    def index_pending(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
        limit: int = 1000,
        dry_run: bool = False,
    ) -> IndexResult:
        recovered = 0 if dry_run else self.recover_stale()
        if dry_run:
            claimable = self._count_claimable(
                knowledge_base_id=knowledge_base_id, document_id=document_id
            )
            return IndexResult(
                claimed=min(claimable, limit),
                recovered=0,
                dry_run=True,
            )
        if self.embedder is None:
            raise EmbeddingError("未配置 embedder。请通过 build_indexer 或测试注入。")
        if self.weaviate is None:
            raise WeaviateUnavailable("未连接 Weaviate。请通过 build_indexer 或测试注入。")

        remaining = max(0, limit)
        result = IndexResult(recovered=recovered)
        while remaining > 0:
            batch_size = min(self.settings.embedding_batch_size, remaining)
            rows = self._claim(
                batch_size,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )
            if not rows:
                break
            result.claimed += len(rows)
            remaining -= len(rows)
            oversize, work, texts = self._split_oversize(rows)
            if oversize:
                self._mark_oversize(oversize)
                result.failed += len(oversize)
            if not work:
                continue
            try:
                vectors = self.embedder.embed(texts)
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                self._mark_failed(work, message, backoff=True)
                result.failed += len(work)
                result.stopped_reason = message
                break
            if len(vectors) != len(work):
                message = (
                    f"embedding 返回 {len(vectors)} 条，切片 {len(work)} 条。"
                    "请缩小 batch 后重试。"
                )
                self._mark_failed(work, message, backoff=True)
                result.failed += len(work)
                result.stopped_reason = message
                break
            dim_error = self._dimension_error(vectors)
            if dim_error:
                self._mark_failed(work, dim_error, backoff=True)
                result.failed += len(work)
                result.stopped_reason = dim_error
                break
            payload = [
                {
                    "chunk_id": row["chunk_id"],
                    "knowledge_base_id": row["knowledge_base_id"],
                    "document_id": row["document_id"],
                    "content": row["content"],
                }
                for row in work
            ]
            try:
                _ok, errors = self.weaviate.upsert_many(payload, vectors)
            except (WeaviateUnavailable, ValueError) as exc:
                self._mark_failed(work, str(exc), backoff=True)
                result.failed += len(work)
                result.stopped_reason = str(exc)
                break
            except Exception as exc:  # noqa: BLE001
                self._mark_failed(work, str(exc), backoff=True)
                result.failed += len(work)
                result.stopped_reason = str(exc)
                break
            failed_ids = self._error_chunk_ids(errors)
            ready_rows = [
                row for row in work if str(row["chunk_id"]) not in failed_ids
            ]
            failed_rows = [
                row for row in work if str(row["chunk_id"]) in failed_ids
            ]
            if ready_rows:
                self._mark_ready([row["chunk_id"] for row in ready_rows])
                result.ready += len(ready_rows)
            if failed_rows:
                by_id = {str(row["chunk_id"]): row for row in failed_rows}
                for err in errors:
                    chunk_id, _, detail = err.partition(":")
                    row = by_id.get(chunk_id.strip())
                    if row is not None:
                        self._mark_failed(
                            [row], detail.strip() or err, backoff=True
                        )
                result.failed += len(failed_rows)
                if not ready_rows:
                    result.stopped_reason = errors[0] if errors else "Weaviate 写入失败"
                    break
        return result

    def retry_failed(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
    ) -> int:
        sql = """
            UPDATE kb_chunk
            SET vector_status = 'pending',
                embed_attempts = 0,
                next_attempt_at = NULL,
                last_error = '',
                vector_updated_at = now()
            WHERE vector_status = 'failed'
              AND last_error NOT LIKE %s
        """
        params: list = [f"{OVERSIZE_PREFIX}%"]
        sql, params = _append_scope(
            sql, params, knowledge_base_id=knowledge_base_id, document_id=document_id
        )
        with self.db.connection() as conn:
            updated = conn.execute(sql, params)
            conn.commit()
        return int(updated.rowcount or 0)

    def adopt_skipped(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
        dry_run: bool = False,
    ) -> int:
        if dry_run:
            sql = "SELECT count(*) AS n FROM kb_chunk WHERE vector_status = 'skipped'"
            params: list = []
            sql, params = _append_scope(
                sql,
                params,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
            )
            with self.db.connection() as conn:
                row = conn.execute(sql, params).fetchone()
            return int(row["n"] if row else 0)
        sql = """
            UPDATE kb_chunk
            SET vector_status = 'pending',
                embed_attempts = 0,
                next_attempt_at = NULL,
                last_error = '',
                vector_updated_at = now()
            WHERE vector_status = 'skipped'
        """
        params = []
        sql, params = _append_scope(
            sql, params, knowledge_base_id=knowledge_base_id, document_id=document_id
        )
        with self.db.connection() as conn:
            updated = conn.execute(sql, params)
            conn.commit()
        return int(updated.rowcount or 0)

    def reset(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        document_id: UUID | None = None,
    ) -> int:
        sql = """
            UPDATE kb_chunk
            SET vector_status = 'pending',
                next_attempt_at = NULL,
                last_error = '',
                embed_attempts = 0,
                vector_updated_at = now()
            WHERE vector_status = 'ready'
        """
        params: list = []
        sql, params = _append_scope(
            sql, params, knowledge_base_id=knowledge_base_id, document_id=document_id
        )
        with self.db.connection() as conn:
            updated = conn.execute(sql, params)
            conn.commit()
        return int(updated.rowcount or 0)

    def stats(self, *, knowledge_base_id: UUID | None = None) -> IndexStats:
        sql = """
            SELECT vector_status, count(*) AS n
            FROM kb_chunk
        """
        params: list = []
        if knowledge_base_id is not None:
            sql += " WHERE knowledge_base_id = %s"
            params.append(knowledge_base_id)
        sql += " GROUP BY vector_status"
        counts = {
            "pending": 0,
            "indexing": 0,
            "ready": 0,
            "failed": 0,
            "skipped": 0,
        }
        with self.db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        for row in rows:
            status = row["vector_status"]
            if status in counts:
                counts[status] = int(row["n"])
        return IndexStats(**counts)

    def recover_stale(self) -> int:
        with self.db.connection() as conn:
            updated = conn.execute(
                """
                UPDATE kb_chunk
                SET vector_status = 'pending',
                    vector_updated_at = now()
                WHERE vector_status = 'indexing'
                  AND (
                    vector_updated_at IS NULL
                    OR vector_updated_at < now() - interval '10 minutes'
                  )
                """
            )
            conn.commit()
        return int(updated.rowcount or 0)

    def _claim(
        self,
        limit: int,
        *,
        knowledge_base_id: UUID | None,
        document_id: UUID | None,
    ) -> list[dict]:
        sql = """
            WITH picked AS (
              SELECT c.chunk_id
              FROM kb_chunk c
              INNER JOIN kb_document d ON d.document_id = c.document_id
              WHERE d.lifecycle_status = 'active'
                AND (
                  c.vector_status = 'pending'
                  OR (
                    c.vector_status = 'failed'
                    AND c.next_attempt_at IS NOT NULL
                    AND c.next_attempt_at <= now()
                  )
                )
        """
        params: list = []
        if knowledge_base_id is not None:
            sql += " AND c.knowledge_base_id = %s"
            params.append(knowledge_base_id)
        if document_id is not None:
            sql += " AND c.document_id = %s"
            params.append(document_id)
        sql += """
              ORDER BY c.created_at, c.chunk_index
              LIMIT %s
              FOR UPDATE OF c SKIP LOCKED
            )
            UPDATE kb_chunk c
            SET vector_status = 'indexing',
                embed_attempts = c.embed_attempts + 1,
                vector_updated_at = now()
            FROM picked
            WHERE c.chunk_id = picked.chunk_id
            RETURNING c.*, (
              SELECT d.title FROM kb_document d WHERE d.document_id = c.document_id
            ) AS document_title
        """
        params.append(limit)
        with self.db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
            conn.commit()
        return [dict(row) for row in rows]

    def _count_claimable(
        self,
        *,
        knowledge_base_id: UUID | None,
        document_id: UUID | None,
    ) -> int:
        sql = """
            SELECT count(*) AS n
            FROM kb_chunk c
            INNER JOIN kb_document d ON d.document_id = c.document_id
            WHERE d.lifecycle_status = 'active'
              AND (
                c.vector_status = 'pending'
                OR (
                  c.vector_status = 'failed'
                  AND c.next_attempt_at IS NOT NULL
                  AND c.next_attempt_at <= now()
                )
              )
        """
        params: list = []
        if knowledge_base_id is not None:
            sql += " AND c.knowledge_base_id = %s"
            params.append(knowledge_base_id)
        if document_id is not None:
            sql += " AND c.document_id = %s"
            params.append(document_id)
        with self.db.connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["n"] if row else 0)

    def _split_oversize(self, rows: list[dict]) -> tuple[list[tuple[dict, int]], list[dict], list[str]]:
        max_chars = self.settings.embedding_max_input_chars
        version = self.settings.embedding_input_version
        oversize: list[tuple[dict, int]] = []
        work: list[dict] = []
        texts: list[str] = []
        for row in rows:
            text = embedding_text(
                title=row.get("document_title") or "",
                heading_path=list(row.get("heading_path") or []),
                content=row.get("content") or "",
                input_version=version,
            )
            if len(text) > max_chars:
                oversize.append((row, len(text)))
            else:
                work.append(row)
                texts.append(text)
        return oversize, work, texts

    def _mark_oversize(self, items: list[tuple[dict, int]]) -> None:
        max_chars = self.settings.embedding_max_input_chars
        with self.db.connection() as conn:
            for row, length in items:
                message = (
                    f"{OVERSIZE_PREFIX} {max_chars} 字符（实际 {length}）。"
                    "请调小 max_chunk_size 或缩短文档。"
                )[:ERROR_LIMIT]
                conn.execute(
                    """
                    UPDATE kb_chunk
                    SET vector_status = 'failed',
                        last_error = %s,
                        next_attempt_at = NULL,
                        vector_updated_at = now()
                    WHERE chunk_id = %s AND vector_status = 'indexing'
                    """,
                    (message, row["chunk_id"]),
                )
            conn.commit()

    def _mark_ready(self, chunk_ids: list) -> None:
        if not chunk_ids:
            return
        with self.db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_chunk
                SET vector_status = 'ready',
                    last_error = '',
                    next_attempt_at = NULL,
                    embedded_at = now(),
                    vector_updated_at = now()
                WHERE chunk_id = ANY(%s) AND vector_status = 'indexing'
                """,
                (list(chunk_ids),),
            )
            conn.commit()

    def _mark_failed(self, rows: list[dict], error: str, *, backoff: bool) -> None:
        if not rows:
            return
        message = (error or "未知错误")[:ERROR_LIMIT]
        max_attempts = self.settings.embedding_max_attempts
        base = self.settings.embedding_retry_base_seconds
        with self.db.connection() as conn:
            for row in rows:
                attempts = int(row["embed_attempts"])
                give_up = (not backoff) or attempts >= max_attempts
                delay = min(3600, base * (2 ** max(attempts - 1, 0)))
                conn.execute(
                    """
                    UPDATE kb_chunk
                    SET vector_status = 'failed',
                        last_error = %s,
                        next_attempt_at = CASE
                          WHEN %s THEN NULL
                          ELSE now() + make_interval(secs => %s)
                        END,
                        vector_updated_at = now()
                    WHERE chunk_id = %s AND vector_status = 'indexing'
                    """,
                    (message, give_up, float(delay), row["chunk_id"]),
                )
            conn.commit()

    def _dimension_error(self, vectors: list[list[float]]) -> str:
        expected = self.settings.embedding_dim
        for vector in vectors:
            if len(vector) != expected:
                return (
                    f"返回维度 {len(vector)} 与配置 {expected} 不一致。"
                    "请核对 EMBEDDING_MODEL / EMBEDDING_DIM，或换 WEAVIATE_COLLECTION。"
                )
        return ""

    @staticmethod
    def _error_chunk_ids(errors: list[str]) -> set[str]:
        ids: set[str] = set()
        for item in errors:
            chunk_id, _, _rest = item.partition(":")
            if chunk_id.strip():
                ids.add(chunk_id.strip())
        return ids


def format_index_stats(stats: IndexStats) -> str:
    text = (
        f"pending {stats.pending} / indexing {stats.indexing} / "
        f"ready {stats.ready} / failed {stats.failed} / skipped {stats.skipped}"
        f"（共 {stats.total}）"
    )
    if stats.skipped > 0:
        text += f"\n历史 skipped {stats.skipped} 条，可加 --adopt-skipped 纳入索引。"
    return text


def format_index_result(result: IndexResult) -> str:
    if result.dry_run:
        return f"dry-run：将领取 {result.claimed} 条。未写向量、未改状态。"
    lines = [
        (
            f"领取 {result.claimed} / ready {result.ready} / "
            f"failed {result.failed} / 回收 {result.recovered}"
        )
    ]
    if result.stopped_reason:
        lines.append(f"已停止：{result.stopped_reason}")
    return "\n".join(lines)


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
