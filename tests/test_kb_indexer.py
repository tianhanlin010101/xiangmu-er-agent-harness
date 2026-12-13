from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.config import Settings, load_settings
from agent_app.knowledge.embeddings import FakeEmbedder
from agent_app.knowledge.exceptions import DatabaseUnavailable, EmbeddingError, WeaviateUnavailable
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.weaviate_store import WeaviateStore

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"


class BoomEmbedder:
    def embed(self, texts):
        raise EmbeddingError("模拟 embedding 不可用")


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


def _upload_pending(ingestor, name: str):
    ingestor.vector_enabled = True
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=name
    )
    result = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert result.status == "inserted"
    assert result.chunks
    assert all(chunk.vector_status == "pending" for chunk in result.chunks)
    return kb, result


def _statuses(ingestor, document_id) -> dict[str, int]:
    rows = ingestor.chunks.list_for_document(document_id)
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.vector_status] = counts.get(row.vector_status, 0) + 1
    return counts


@pytest.mark.integration
def test_index_pending_all_ready() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量-{uuid4().hex[:8]}")
        embedder = FakeEmbedder(dim=settings.embedding_dim)
        indexer = ChunkIndexer(
            db=ingestor.db, settings=settings, embedder=embedder, weaviate=store
        )
        result = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert result.failed == 0
        assert result.ready == len(uploaded.chunks)
        assert _statuses(ingestor, uploaded.document.document_id) == {
            "ready": len(uploaded.chunks)
        }
        assert store.count(str(kb.knowledge_base_id)) == len(uploaded.chunks)
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_second_run_is_noop() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量二次-{uuid4().hex[:8]}")
        embedder = FakeEmbedder(dim=settings.embedding_dim)
        indexer = ChunkIndexer(
            db=ingestor.db, settings=settings, embedder=embedder, weaviate=store
        )
        first = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        calls = len(embedder.calls)
        count = store.count(str(kb.knowledge_base_id))
        second = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert first.ready == len(uploaded.chunks)
        assert second.claimed == 0
        assert second.ready == 0
        assert len(embedder.calls) == calls
        assert store.count(str(kb.knowledge_base_id)) == count
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_failure_sets_backoff_then_retry_recovers() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量失败-{uuid4().hex[:8]}")
        indexer = ChunkIndexer(
            db=ingestor.db,
            settings=settings,
            embedder=BoomEmbedder(),
            weaviate=store,
        )
        failed = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert failed.failed == len(uploaded.chunks)
        with ingestor.db.connection() as conn:
            row = conn.execute(
                """
                SELECT vector_status, next_attempt_at, last_error
                FROM kb_chunk WHERE document_id = %s LIMIT 1
                """,
                (uploaded.document.document_id,),
            ).fetchone()
        assert row["vector_status"] == "failed"
        assert row["next_attempt_at"] is not None
        assert "模拟" in row["last_error"]
        reset = indexer.retry_failed(knowledge_base_id=kb.knowledge_base_id)
        assert reset == len(uploaded.chunks)
        indexer.embedder = FakeEmbedder(dim=settings.embedding_dim)
        recovered = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert recovered.ready == len(uploaded.chunks)
        assert _statuses(ingestor, uploaded.document.document_id) == {
            "ready": len(uploaded.chunks)
        }
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_reindex_overwrites_in_place() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量重跑-{uuid4().hex[:8]}")
        indexer = ChunkIndexer(
            db=ingestor.db,
            settings=settings,
            embedder=FakeEmbedder(dim=settings.embedding_dim),
            weaviate=store,
        )
        indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        before = store.count(str(kb.knowledge_base_id))
        n = indexer.reset(knowledge_base_id=kb.knowledge_base_id)
        assert n == len(uploaded.chunks)
        assert _statuses(ingestor, uploaded.document.document_id) == {
            "pending": len(uploaded.chunks)
        }
        again = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert again.ready == len(uploaded.chunks)
        assert store.count(str(kb.knowledge_base_id)) == before
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_purge_removes_objects() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量清理-{uuid4().hex[:8]}")
        indexer = ChunkIndexer(
            db=ingestor.db,
            settings=settings,
            embedder=FakeEmbedder(dim=settings.embedding_dim),
            weaviate=store,
        )
        indexer.index_pending(document_id=uploaded.document.document_id)
        assert store.count(str(kb.knowledge_base_id)) == len(uploaded.chunks)
        deleted = store.delete_document(str(uploaded.document.document_id))
        assert deleted >= len(uploaded.chunks)
        assert store.count(str(kb.knowledge_base_id)) == 0
        ingestor.documents.purge(uploaded.document.document_id)
        assert ingestor.documents.get(uploaded.document.document_id) is None
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_oversize_is_permanent_and_not_retried() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    original_limit = settings.embedding_max_input_chars
    try:
        kb, uploaded = _upload_pending(ingestor, f"向量超长-{uuid4().hex[:8]}")
        settings.embedding_max_input_chars = 1
        embedder = FakeEmbedder(dim=settings.embedding_dim)
        indexer = ChunkIndexer(
            db=ingestor.db, settings=settings, embedder=embedder, weaviate=store
        )
        result = indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
        assert result.failed == len(uploaded.chunks)
        assert result.ready == 0
        assert embedder.calls == []
        with ingestor.db.connection() as conn:
            row = conn.execute(
                """
                SELECT last_error, next_attempt_at FROM kb_chunk
                WHERE document_id = %s LIMIT 1
                """,
                (uploaded.document.document_id,),
            ).fetchone()
        assert row["last_error"].startswith("输入超过")
        assert row["next_attempt_at"] is None
        assert indexer.retry_failed(knowledge_base_id=kb.knowledge_base_id) == 0
        assert _statuses(ingestor, uploaded.document.document_id) == {
            "failed": len(uploaded.chunks)
        }
    finally:
        settings.embedding_max_input_chars = original_limit
        _close_weaviate(store)


@pytest.mark.integration
def test_collection_dimension_guard() -> None:
    settings, _ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    try:
        kb_id = uuid4()
        doc_id = uuid4()
        chunk_id = uuid4()
        good = FakeEmbedder(dim=settings.embedding_dim).embed(["维度守卫"])[0]
        store.upsert_many(
            [
                {
                    "chunk_id": chunk_id,
                    "knowledge_base_id": kb_id,
                    "document_id": doc_id,
                    "content": "维度守卫",
                }
            ],
            [good],
        )
        before = store.count(str(kb_id))
        with pytest.raises(ValueError, match="维度"):
            store.upsert_many(
                [
                    {
                        "chunk_id": uuid4(),
                        "knowledge_base_id": kb_id,
                        "document_id": doc_id,
                        "content": "错误维度",
                    }
                ],
                [[0.1] * 8],
            )
        assert store.count(str(kb_id)) == before
        store.delete_document(str(doc_id))
    finally:
        _close_weaviate(store)


@pytest.mark.integration
def test_retry_resets_attempts() -> None:
    settings, ingestor = _open_ingestor()
    store = _open_weaviate(settings)
    original_max = settings.embedding_max_attempts
    try:
        settings.embedding_max_attempts = 5
        kb, uploaded = _upload_pending(ingestor, f"向量重试次数-{uuid4().hex[:8]}")
        indexer = ChunkIndexer(
            db=ingestor.db,
            settings=settings,
            embedder=BoomEmbedder(),
            weaviate=store,
        )
        for _ in range(5):
            indexer.index_pending(knowledge_base_id=kb.knowledge_base_id)
            with ingestor.db.connection() as conn:
                conn.execute(
                    """
                    UPDATE kb_chunk
                    SET next_attempt_at = now()
                    WHERE document_id = %s AND vector_status = 'failed'
                    """,
                    (uploaded.document.document_id,),
                )
                conn.commit()
        with ingestor.db.connection() as conn:
            row = conn.execute(
                """
                SELECT embed_attempts, vector_status FROM kb_chunk
                WHERE document_id = %s LIMIT 1
                """,
                (uploaded.document.document_id,),
            ).fetchone()
        assert row["vector_status"] == "failed"
        assert int(row["embed_attempts"]) == 5
        assert indexer.retry_failed(knowledge_base_id=kb.knowledge_base_id) == len(
            uploaded.chunks
        )
        with ingestor.db.connection() as conn:
            row = conn.execute(
                """
                SELECT embed_attempts, vector_status FROM kb_chunk
                WHERE document_id = %s LIMIT 1
                """,
                (uploaded.document.document_id,),
            ).fetchone()
        assert row["vector_status"] == "pending"
        assert int(row["embed_attempts"]) == 0
    finally:
        settings.embedding_max_attempts = original_max
        _close_weaviate(store)


@pytest.mark.integration
def test_adopt_skipped_moves_to_pending() -> None:
    settings, ingestor = _open_ingestor()
    ingestor.vector_enabled = False
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"向量收养-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert uploaded.status == "inserted"
    assert all(chunk.vector_status == "skipped" for chunk in uploaded.chunks)
    indexer = ChunkIndexer(db=ingestor.db, settings=settings)
    preview = indexer.adopt_skipped(
        knowledge_base_id=kb.knowledge_base_id, dry_run=True
    )
    assert preview == len(uploaded.chunks)
    assert _statuses(ingestor, uploaded.document.document_id) == {
        "skipped": len(uploaded.chunks)
    }
    moved = indexer.adopt_skipped(knowledge_base_id=kb.knowledge_base_id)
    assert moved == len(uploaded.chunks)
    assert _statuses(ingestor, uploaded.document.document_id) == {
        "pending": len(uploaded.chunks)
    }


def _load_index_cli():
    spec = importlib.util.spec_from_file_location(
        "index_kb_chunks_cli", ROOT / "scripts" / "index_kb_chunks.py"
    )
    cli = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(cli)
    return cli


def test_cli_dry_run_rejects_state_flags() -> None:
    cli = _load_index_cli()
    with pytest.raises(SystemExit) as caught:
        cli.main(["--kb-id", str(uuid4()), "--reindex", "--dry-run"])
    assert caught.value.code == 2


def test_cli_adopt_requires_embedding(monkeypatch) -> None:
    cli = _load_index_cli()
    monkeypatch.setattr(
        cli,
        "load_settings",
        lambda: Settings(llm_api_key="sk-test", embedding_enabled=False, postgres_dsn=""),
    )
    code = cli.main(["--kb-id", str(uuid4()), "--adopt-skipped"])
    assert code == 1


@pytest.mark.integration
def test_cli_adopt_dry_run_prints_only(monkeypatch, capsys) -> None:
    settings, ingestor = _open_ingestor()
    ingestor.vector_enabled = False
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"收养预览-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert uploaded.status == "inserted"
    assert all(chunk.vector_status == "skipped" for chunk in uploaded.chunks)
    cli = _load_index_cli()
    monkeypatch.setattr(
        cli,
        "load_settings",
        lambda: Settings(
            llm_api_key="sk-test",
            embedding_enabled=True,
            embedding_base_url="https://api.siliconflow.cn/v1",
            embedding_api_key="sk-fake",
            embedding_model="BAAI/bge-m3",
            postgres_dsn=settings.postgres_dsn,
        ),
    )
    code = cli.main(
        ["--kb-id", str(kb.knowledge_base_id), "--adopt-skipped", "--dry-run"]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "将纳入" in captured.out
    assert str(len(uploaded.chunks)) in captured.out
    assert _statuses(ingestor, uploaded.document.document_id) == {
        "skipped": len(uploaded.chunks)
    }


def test_integration_uses_test_collection(monkeypatch) -> None:
    captured: list[str] = []

    class FakeStore:
        def __init__(self, url, grpc_port, collection) -> None:
            captured.append(collection)
            self.collection = collection

        def ensure_collection(self) -> None:
            return None

    monkeypatch.setattr(sys.modules[__name__], "WeaviateStore", FakeStore)
    settings = type(
        "S",
        (),
        {"weaviate_url": "http://127.0.0.1:8080", "weaviate_grpc_port": 50051},
    )()
    store = _open_weaviate(settings)
    assert store.collection.startswith("KbChunk_test_")
    assert captured[0].startswith("KbChunk_test_")
