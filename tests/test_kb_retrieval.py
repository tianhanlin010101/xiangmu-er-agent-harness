from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from agent_app.config import load_settings
from agent_app.knowledge.embeddings import FakeEmbedder
from agent_app.knowledge.exceptions import DatabaseUnavailable, WeaviateUnavailable
from agent_app.knowledge.factory import build_ingestor, build_retriever, parse_kb_ids
from agent_app.knowledge.fts_store import FtsHit, PgFtsStore
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.retrieval import HybridRetriever, fuse
from agent_app.knowledge.weaviate_store import WeaviateStore
from agent_app.tools.kb_search import EMPTY, make_kb_tool

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"


class _Hit:
    def __init__(self, chunk_id: UUID, rank: int) -> None:
        self.chunk_id = chunk_id
        self.rank = rank


class FakeRetriever:
    def __init__(self, hits=None) -> None:
        self.hits = hits or []
        self.queries: list[str] = []

    def search(self, *, query, knowledge_base_ids, limit=5):
        self.queries.append(query)
        return self.hits[:limit]


def test_fuse_ranks_by_reciprocal_rank() -> None:
    a, b = uuid4(), uuid4()
    fused = fuse([_Hit(a, 1)], [_Hit(b, 1), _Hit(a, 2)], k=60)
    assert fused[0][0] == a
    assert fused[0][2] == 1
    assert fused[0][3] == 2
    assert fused[1][0] == b
    assert fused[0][1] > fused[1][1]


def test_fuse_dedups_same_chunk() -> None:
    a = uuid4()
    fused = fuse([_Hit(a, 1), _Hit(a, 9)], [_Hit(a, 3)])
    assert len(fused) == 1
    assert fused[0][0] == a
    assert fused[0][2] == 1
    assert fused[0][3] == 3


def test_fuse_tie_break_is_stable() -> None:
    low, high = sorted([uuid4(), uuid4()])
    fused = fuse([_Hit(high, 1)], [_Hit(low, 1)], k=60)
    assert fused[0][1] == fused[1][1]
    assert [item[0] for item in fused] == [low, high]


def test_fuse_weights_prefer_vector() -> None:
    vec_only, fts_only = uuid4(), uuid4()
    fused = fuse(
        [_Hit(fts_only, 1)], [_Hit(vec_only, 1)], w_fts=0.3, w_vec=0.7
    )
    assert [item[0] for item in fused] == [vec_only, fts_only]


def test_fuse_both_paths_still_first() -> None:
    both, vec_only = uuid4(), uuid4()
    fused = fuse(
        [_Hit(both, 5)],
        [_Hit(both, 5), _Hit(vec_only, 1)],
        w_fts=0.3,
        w_vec=0.7,
    )
    assert fused[0][0] == both
    assert fused[1][0] == vec_only


def test_fuse_normalizes_weights() -> None:
    a, b = uuid4(), uuid4()
    first = fuse([_Hit(a, 1)], [_Hit(b, 2)], w_fts=0.3, w_vec=0.7)
    second = fuse([_Hit(a, 1)], [_Hit(b, 2)], w_fts=3, w_vec=7)
    assert first == second


def test_fuse_rejects_all_zero_weights() -> None:
    with pytest.raises(ValueError, match="同时为 0"):
        fuse([], [], w_fts=0, w_vec=0)


def _load_eval_cli():
    spec = importlib.util.spec_from_file_location(
        "eval_retrieval_cli", ROOT / "scripts" / "eval_retrieval.py"
    )
    cli = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(cli)
    return cli


class _FakeConn:
    def __init__(self, chunks: dict) -> None:
        self.chunks = chunks
        self._rows: list = []

    def execute(self, sql, params):
        ids = list(params[0])
        if "lifecycle_status" in sql:
            self._rows = [{"chunk_id": cid} for cid in ids if cid in self.chunks]
        else:
            self._rows = [self.chunks[cid] for cid in ids if cid in self.chunks]
        return self

    def fetchall(self):
        return self._rows

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


class _FakeDb:
    def __init__(self, chunks: dict) -> None:
        self.chunks = chunks

    def connection(self):
        return _FakeConn(self.chunks)


class _FakeFts:
    def __init__(self, hits) -> None:
        self.hits = hits

    def search(self, **kwargs):
        return list(self.hits)


class _FakeWv:
    def __init__(self, hits) -> None:
        self.hits = hits

    def search(self, **kwargs):
        return list(self.hits)

    def close(self) -> None:
        return None


class _FakeEmb:
    def embed(self, texts):
        return [[0.1, 0.2] for _ in texts]


def _chunk_row(chunk_id, *, doc, kb, heading: str):
    return {
        "chunk_id": chunk_id,
        "document_id": doc,
        "knowledge_base_id": kb,
        "heading": heading,
        "content": heading,
    }


def test_eval_heading_norm_equals_not_substring() -> None:
    cli = _load_eval_cli()
    assert cli._norm("4. 到账时间") == "到账时间"
    assert cli._norm("2.3 不支持退货的商品") == "不支持退货的商品"
    assert cli._match("4. 到账时间", ["到账时间"])
    assert cli._match("4. 到账时间", ["4. 到账时间"])
    assert not cli._match("3. 退款金额与运费", ["退款"])


def test_suggest_threshold_returns_midpoint() -> None:
    cli = _load_eval_cli()
    assert cli.suggest_threshold([0.72, 0.79], [0.53, 0.57]) == pytest.approx(0.645)


def test_suggest_threshold_none_when_overlap() -> None:
    cli = _load_eval_cli()
    assert cli.suggest_threshold([0.60], [0.61]) is None
    assert cli.suggest_threshold([], [0.5]) is None


def test_hit_carries_raw_scores() -> None:
    a, b = uuid4(), uuid4()
    doc, kb = uuid4(), uuid4()
    chunks = {
        a: _chunk_row(a, doc=doc, kb=kb, heading="A"),
        b: _chunk_row(b, doc=doc, kb=kb, heading="B"),
    }
    fts_hit = FtsHit(
        chunk_id=a,
        document_id=doc,
        knowledge_base_id=kb,
        heading="A",
        content="A",
        score=0.05,
        rank=1,
    )
    retriever = HybridRetriever(
        db=_FakeDb(chunks),
        fts=_FakeFts([fts_hit]),
        embedder=_FakeEmb(),
        weaviate=_FakeWv([{"chunk_id": b, "score": 0.8}, {"chunk_id": a, "score": 0.72}]),
        min_vector_score=0.0,
    )
    hits = retriever.search(query="q", knowledge_base_ids=[kb], limit=5)
    by_id = {hit.chunk_id: hit for hit in hits}
    assert by_id[a].fts_score == pytest.approx(0.05)
    assert by_id[a].vector_score == pytest.approx(0.72)
    assert by_id[b].fts_score is None
    assert by_id[b].vector_score == pytest.approx(0.8)


def test_low_vector_hits_dropped() -> None:
    fts_id, vec_id = uuid4(), uuid4()
    doc, kb = uuid4(), uuid4()
    chunks = {
        fts_id: _chunk_row(fts_id, doc=doc, kb=kb, heading="FTS"),
        vec_id: _chunk_row(vec_id, doc=doc, kb=kb, heading="VEC"),
    }
    fts_hit = FtsHit(
        chunk_id=fts_id,
        document_id=doc,
        knowledge_base_id=kb,
        heading="FTS",
        content="FTS",
        score=0.02,
        rank=1,
    )
    retriever = HybridRetriever(
        db=_FakeDb(chunks),
        fts=_FakeFts([fts_hit]),
        embedder=_FakeEmb(),
        weaviate=_FakeWv([{"chunk_id": vec_id, "score": 0.4}]),
        min_vector_score=0.6,
    )
    hits = retriever.search(query="q", knowledge_base_ids=[kb], limit=5)
    assert [hit.chunk_id for hit in hits] == [fts_id]
    assert hits[0].vector_rank is None
    assert hits[0].fts_rank == 1


def test_low_vector_not_resurrected_by_fts() -> None:
    cid = uuid4()
    doc, kb = uuid4(), uuid4()
    chunks = {cid: _chunk_row(cid, doc=doc, kb=kb, heading="BOTH")}
    fts_hit = FtsHit(
        chunk_id=cid,
        document_id=doc,
        knowledge_base_id=kb,
        heading="BOTH",
        content="BOTH",
        score=0.02,
        rank=1,
    )
    retriever = HybridRetriever(
        db=_FakeDb(chunks),
        fts=_FakeFts([fts_hit]),
        embedder=_FakeEmb(),
        weaviate=_FakeWv([{"chunk_id": cid, "score": 0.4}]),
        min_vector_score=0.6,
    )
    assert retriever.search(query="q", knowledge_base_ids=[kb], limit=5) == []


def test_retriever_close_is_idempotent() -> None:
    class Dummy:
        def __init__(self) -> None:
            self.closed = 0

        def close(self) -> None:
            self.closed += 1

    dummy = Dummy()
    retriever = HybridRetriever(db=None, fts=None, weaviate=dummy)
    retriever.close()
    retriever.close()
    assert dummy.closed == 1
    assert retriever.weaviate is None


def test_tool_returns_json_and_empty_message() -> None:
    kb_id = uuid4()
    chunk_id = uuid4()
    hit = type(
        "H",
        (),
        {
            "chunk_id": chunk_id,
            "heading": "到账时间",
            "content": "1–3 个工作日",
            "score": 0.03,
        },
    )()
    tool = make_kb_tool(FakeRetriever([hit]), [kb_id])
    payload = json.loads(tool.invoke({"query": "退款多久到账"}))
    assert payload[0]["chunk_id"] == str(chunk_id)
    assert payload[0]["heading"] == "到账时间"
    empty = make_kb_tool(FakeRetriever([]), [kb_id])
    assert empty.invoke({"query": "没有这篇"}) == EMPTY


def _open_ingestor():
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return settings, build_ingestor(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


def _open_weaviate(settings) -> WeaviateStore:
    name = f"KbChunk_test_{uuid4().hex[:8]}"
    try:
        store = WeaviateStore(settings.weaviate_url, settings.weaviate_grpc_port, name)
        store.ensure_collection()
        return store
    except WeaviateUnavailable as exc:
        pytest.skip(f"Weaviate 不可用（{exc}）")


def _close_weaviate(store: WeaviateStore | None) -> None:
    if store is None:
        return
    try:
        store.drop_collection()
    finally:
        store.close()


def _prepare_refund(ingestor, settings, *, index_vectors: bool):
    ingestor.vector_enabled = True
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"检索-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert uploaded.status == "inserted"
    assert 8 <= len(uploaded.chunks) <= 12
    fts = PgFtsStore(ingestor.db, settings)
    fts.backfill(document_id=uploaded.document.document_id)
    store = None
    if index_vectors:
        store = _open_weaviate(settings)
        indexer = ChunkIndexer(
            db=ingestor.db,
            settings=settings,
            embedder=FakeEmbedder(dim=settings.embedding_dim),
            weaviate=store,
        )
        result = indexer.index_pending(document_id=uploaded.document.document_id)
        assert result.failed == 0
    return kb, uploaded, fts, store


@pytest.mark.integration
def test_hybrid_returns_hits() -> None:
    settings, ingestor = _open_ingestor()
    store = None
    try:
        kb, uploaded, fts, store = _prepare_refund(
            ingestor, settings, index_vectors=True
        )
        retriever = HybridRetriever(
            db=ingestor.db,
            fts=fts,
            embedder=FakeEmbedder(dim=settings.embedding_dim),
            weaviate=store,
        )
        hits = retriever.search(
            query="退款多久到账",
            knowledge_base_ids=[kb.knowledge_base_id],
            today=date(2026, 6, 1),
        )
        assert hits
        assert hits[0].document_id == uploaded.document.document_id
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_fts_only_when_weaviate_missing() -> None:
    settings, ingestor = _open_ingestor()
    kb, uploaded, fts, _store = _prepare_refund(
        ingestor, settings, index_vectors=False
    )
    retriever = HybridRetriever(db=ingestor.db, fts=fts, embedder=None, weaviate=None)
    hits = retriever.search(
        query="退款多久到账",
        knowledge_base_ids=[kb.knowledge_base_id],
        today=date(2026, 6, 1),
    )
    assert hits
    assert all(hit.vector_rank is None for hit in hits)
    assert hits[0].fts_rank == 1


@pytest.mark.integration
def test_disabled_document_filtered() -> None:
    settings, ingestor = _open_ingestor()
    kb, uploaded, fts, _store = _prepare_refund(
        ingestor, settings, index_vectors=False
    )
    retriever = HybridRetriever(db=ingestor.db, fts=fts)
    before = retriever.search(
        query="退款多久到账",
        knowledge_base_ids=[kb.knowledge_base_id],
        today=date(2026, 6, 1),
    )
    assert before
    ingestor.documents.set_lifecycle(
        document_id=uploaded.document.document_id,
        status="disabled",
        updated_by="bob",
        reason="口径待审",
    )
    after = retriever.search(
        query="退款多久到账",
        knowledge_base_ids=[kb.knowledge_base_id],
        today=date(2026, 6, 1),
    )
    assert after == []


@pytest.mark.integration
def test_hybrid_weights_change_order() -> None:
    settings, ingestor = _open_ingestor()
    store = None
    try:
        kb, _uploaded, fts, store = _prepare_refund(
            ingestor, settings, index_vectors=True
        )
        embedder = FakeEmbedder(dim=settings.embedding_dim)
        shared = dict(
            db=ingestor.db,
            fts=fts,
            embedder=embedder,
            weaviate=store,
            pool=20,
        )
        equal = HybridRetriever(**shared, w_fts=1, w_vec=1)
        weighted = HybridRetriever(**shared, w_fts=0.3, w_vec=0.7)
        query = dict(
            query="退款多久到账",
            knowledge_base_ids=[kb.knowledge_base_id],
            limit=20,
            today=date(2026, 6, 1),
        )
        eq_hits = equal.search(**query)
        w_hits = weighted.search(**query)
        assert eq_hits and w_hits
        vec_only = next((hit for hit in w_hits if hit.fts_rank is None), None)
        fts_only = next((hit for hit in w_hits if hit.vector_rank is None), None)
        if vec_only is not None and fts_only is not None:
            order = {hit.chunk_id: index for index, hit in enumerate(w_hits)}
            assert order[vec_only.chunk_id] < order[fts_only.chunk_id]
        else:
            assert [hit.chunk_id for hit in eq_hits[:5]] != [
                hit.chunk_id for hit in w_hits[:5]
            ]
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_vector_mode_without_weaviate_returns_empty() -> None:
    settings, ingestor = _open_ingestor()
    kb, _uploaded, fts, _store = _prepare_refund(
        ingestor, settings, index_vectors=False
    )
    retriever = HybridRetriever(db=ingestor.db, fts=fts, weaviate=None)
    hits = retriever.search(
        query="退款多久到账",
        knowledge_base_ids=[kb.knowledge_base_id],
        mode="vector",
        today=date(2026, 6, 1),
    )
    assert hits == []


@pytest.mark.integration
def test_negative_query_returns_empty() -> None:
    settings = load_settings()
    kb_ids = parse_kb_ids(settings.kb_ids)
    if not kb_ids or not settings.postgres_dsn.strip():
        pytest.skip("未配置 KB_IDS 或 POSTGRES_DSN")
    try:
        retriever = build_retriever(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用：{exc}")
    if retriever is None:
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        hits = retriever.search(
            query="发票税率是多少", knowledge_base_ids=kb_ids, limit=5
        )
        assert hits == []
    finally:
        retriever.close()
