"""全文 + 向量召回，RRF 融合。无状态：不写库、不改图。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from agent_app.knowledge.exceptions import EmbeddingError, WeaviateUnavailable

logger = logging.getLogger(__name__)

_INF_RANK = 10**9


@dataclass(frozen=True)
class Hit:
    chunk_id: UUID
    document_id: UUID
    knowledge_base_id: UUID
    heading: str
    content: str
    score: float
    fts_rank: int | None
    vector_rank: int | None
    fts_score: float | None = None
    vector_score: float | None = None


@dataclass(frozen=True)
class _Ranked:
    chunk_id: UUID
    rank: int


def _chunk_id(hit) -> UUID:
    if isinstance(hit, dict):
        return hit["chunk_id"]
    return hit.chunk_id


def _rank(hit) -> int:
    if isinstance(hit, dict):
        return int(hit["rank"])
    return int(hit.rank)


def _score(hit) -> float:
    if isinstance(hit, dict):
        return float(hit["score"])
    return float(hit.score)


def _rerank(hits: list) -> list[_Ranked]:
    seen: set[UUID] = set()
    out: list[_Ranked] = []
    for hit in hits:
        cid = _chunk_id(hit)
        if cid in seen:
            continue
        seen.add(cid)
        out.append(_Ranked(chunk_id=cid, rank=len(out) + 1))
    return out


def _normalized_weights(w_fts: float, w_vec: float) -> tuple[float, float]:
    if w_fts < 0:
        raise ValueError("RRF_FTS_WEIGHT 必须 >= 0。")
    if w_vec < 0:
        raise ValueError("RRF_VECTOR_WEIGHT 必须 >= 0。")
    total = w_fts + w_vec
    if total <= 0:
        raise ValueError("RRF_FTS_WEIGHT 与 RRF_VECTOR_WEIGHT 不能同时为 0。")
    return w_fts / total, w_vec / total


def fuse(
    fts_hits,
    vec_hits,
    *,
    k: int = 60,
    w_fts: float = 1.0,
    w_vec: float = 1.0,
) -> list[tuple[UUID, float, int | None, int | None]]:
    """纯函数：RRF 合并，按 (-score, min_rank, chunk_id) 排序。"""
    w_fts, w_vec = _normalized_weights(w_fts, w_vec)
    scores: dict[UUID, float] = {}
    fts_rank: dict[UUID, int] = {}
    vec_rank: dict[UUID, int] = {}
    for hit in fts_hits:
        cid = _chunk_id(hit)
        if cid in fts_rank:
            continue
        rank = _rank(hit)
        fts_rank[cid] = rank
        scores[cid] = scores.get(cid, 0.0) + w_fts / (k + rank)
    for hit in vec_hits:
        cid = _chunk_id(hit)
        if cid in vec_rank:
            continue
        rank = _rank(hit)
        vec_rank[cid] = rank
        scores[cid] = scores.get(cid, 0.0) + w_vec / (k + rank)

    def key(cid: UUID):
        ranks = [r for r in (fts_rank.get(cid), vec_rank.get(cid)) if r is not None]
        min_rank = min(ranks) if ranks else _INF_RANK
        return (-scores[cid], min_rank, cid)

    return [
        (cid, scores[cid], fts_rank.get(cid), vec_rank.get(cid))
        for cid in sorted(scores, key=key)
    ]


class HybridRetriever:
    def __init__(
        self,
        *,
        db,
        fts,
        embedder=None,
        weaviate=None,
        pool: int = 20,
        k: int = 60,
        w_fts: float = 1.0,
        w_vec: float = 1.0,
        min_vector_score: float = 0.0,
    ) -> None:
        self.db = db
        self.fts = fts
        self.embedder = embedder
        self.weaviate = weaviate
        self.pool = pool
        self.k = k
        self.w_fts, self.w_vec = _normalized_weights(w_fts, w_vec)
        self.min_vector_score = min_vector_score

    def close(self) -> None:
        if self.weaviate is not None:
            self.weaviate.close()
            self.weaviate = None

    def search(
        self,
        *,
        query: str,
        knowledge_base_ids: list[UUID] | None = None,
        limit: int = 5,
        mode: str = "auto",
        today: date | None = None,
    ) -> list[Hit]:
        resolved = "auto" if mode in {"auto", "hybrid"} else mode
        if resolved not in {"auto", "fts", "vector"}:
            raise ValueError("mode 只能是 auto、hybrid、fts 或 vector。")
        want_fts = resolved in {"auto", "fts"}
        want_vec = resolved in {"auto", "vector"}
        fts_raw: list = []
        vec_raw: list = []

        if want_fts:
            try:
                fts_raw = self.fts.search(
                    query=query,
                    knowledge_base_ids=knowledge_base_ids,
                    limit=self.pool,
                    today=today,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("全文检索失败，降级为向量：%s", exc)
                fts_raw = []

        if want_vec:
            if self.weaviate is None or self.embedder is None:
                logger.warning("向量检索不可用，已跳过。")
                if resolved == "vector":
                    return []
            else:
                try:
                    vector = self.embedder.embed([query])[0]
                    vec_raw = self.weaviate.search(
                        vector=vector,
                        knowledge_base_ids=knowledge_base_ids,
                        limit=self.pool,
                    )
                except (WeaviateUnavailable, EmbeddingError, ValueError) as exc:
                    logger.warning("向量检索失败，降级为全文：%s", exc)
                    vec_raw = []

        fts_raw_score = {_chunk_id(hit): _score(hit) for hit in fts_raw}
        vec_raw_score = {_chunk_id(hit): _score(hit) for hit in vec_raw}
        if self.min_vector_score > 0 and vec_raw:
            before = len(vec_raw)
            dropped = {
                _chunk_id(hit)
                for hit in vec_raw
                if _score(hit) < self.min_vector_score
            }
            vec_raw = [hit for hit in vec_raw if _chunk_id(hit) not in dropped]
            fts_raw = [hit for hit in fts_raw if _chunk_id(hit) not in dropped]
            if before and not vec_raw:
                logger.info("向量命中全部低于 %.2f，已丢弃", self.min_vector_score)

        if not fts_raw and not vec_raw:
            return []

        allowed = self._active_ids(
            [_chunk_id(hit) for hit in fts_raw] + [_chunk_id(hit) for hit in vec_raw],
            today=today,
        )
        fts_ranked = _rerank([hit for hit in fts_raw if _chunk_id(hit) in allowed])
        vec_ranked = _rerank([hit for hit in vec_raw if _chunk_id(hit) in allowed])
        fused = fuse(
            fts_ranked,
            vec_ranked,
            k=self.k,
            w_fts=self.w_fts,
            w_vec=self.w_vec,
        )[: max(0, limit)]
        return self._hydrate(fused, fts_raw_score, vec_raw_score)

    def _active_ids(
        self, chunk_ids: list[UUID], *, today: date | None
    ) -> set[UUID]:
        if not chunk_ids:
            return set()
        unique = list(dict.fromkeys(chunk_ids))
        day = today or date.today()
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT c.chunk_id
                FROM kb_chunk c
                JOIN kb_document d ON d.document_id = c.document_id
                WHERE c.chunk_id = ANY(%s)
                  AND d.lifecycle_status = 'active'
                  AND (d.effective_from IS NULL OR d.effective_from <= %s)
                  AND (d.effective_to IS NULL OR d.effective_to >= %s)
                """,
                (unique, day, day),
            ).fetchall()
        return {row["chunk_id"] for row in rows}

    def _hydrate(
        self,
        fused: list[tuple[UUID, float, int | None, int | None]],
        fts_raw_score: dict[UUID, float] | None = None,
        vec_raw_score: dict[UUID, float] | None = None,
    ) -> list[Hit]:
        if not fused:
            return []
        ids = [item[0] for item in fused]
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT chunk_id, document_id, knowledge_base_id, heading, content
                FROM kb_chunk
                WHERE chunk_id = ANY(%s)
                """,
                (ids,),
            ).fetchall()
        by_id = {row["chunk_id"]: row for row in rows}
        hits: list[Hit] = []
        for chunk_id, score, fts_rank, vector_rank in fused:
            row = by_id.get(chunk_id)
            if row is None:
                continue
            hits.append(
                Hit(
                    chunk_id=chunk_id,
                    document_id=row["document_id"],
                    knowledge_base_id=row["knowledge_base_id"],
                    heading=row["heading"] or "",
                    content=row["content"] or "",
                    score=score,
                    fts_rank=fts_rank,
                    vector_rank=vector_rank,
                    fts_score=(fts_raw_score or {}).get(chunk_id),
                    vector_score=(vec_raw_score or {}).get(chunk_id),
                )
            )
        return hits
