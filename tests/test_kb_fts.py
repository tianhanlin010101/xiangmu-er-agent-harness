from __future__ import annotations

from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.fts_store import PgFtsStore
from agent_app.knowledge.tokenizer import (
    STOPWORDS,
    build_tsquery,
    tokenize_for_index,
    tokenize_for_query,
    tokenizer_version,
)

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"
FTS_DOC = ROOT / "tests" / "fixtures" / "fts_policy.md"


def _open():
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        ingestor = build_ingestor(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")
    return settings, ingestor


def test_tokenize_splits_chinese() -> None:
    text = tokenize_for_index(
        "退款政策",
        ["七天无理由"],
        "签收后七天内可申请仅退款。",
    )
    tokens = text.split()
    assert "退款" in tokens
    assert "七天无理由" in tokens
    assert "仅退款" in tokens


def test_tokenize_strips_operators() -> None:
    tokens = tokenize_for_query("退款 & 时效 | (仅退款)!")
    joined = "".join(tokens)
    for ch in "&|!()":
        assert ch not in joined
    assert "退款" in tokens
    query = build_tsquery(tokens, mode="or")
    assert "(" not in query
    assert ")" not in query
    assert "!" not in query


def test_build_tsquery_or_and() -> None:
    assert build_tsquery(["退款", "时效"], "or") == "退款 | 时效"
    assert build_tsquery(["退款", "时效"], "and") == "退款 & 时效"
    assert build_tsquery([], "or") == ""
    with pytest.raises(ValueError, match="or 或 and"):
        build_tsquery(["退款"], "xor")


def test_stopwords_removed() -> None:
    assert "不" not in STOPWORDS
    assert "无" not in STOPWORDS
    assert "没" not in STOPWORDS
    tokens = tokenize_for_query("可以退款吗 怎么处理")
    assert "可以" not in tokens
    assert "吗" not in tokens
    assert "怎么" not in tokens
    assert "退款" in tokens
    kept = tokenize_for_query("不支持无理由")
    assert "不" in kept or any("不" in token for token in kept)
    assert "无" in kept or any("无" in token for token in kept)


@pytest.mark.integration
def test_backfill_fills_tokens() -> None:
    settings, ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"全文回填-{uuid4().hex[:8]}"
    )
    ingestor.vector_enabled = False
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert uploaded.status == "inserted"
    assert len(uploaded.chunks) >= 5
    assert all(chunk.vector_status == "skipped" for chunk in uploaded.chunks)
    store = PgFtsStore(ingestor.db, settings)
    done = store.backfill(document_id=uploaded.document.document_id)
    assert done == len(uploaded.chunks)
    with ingestor.db.connection() as conn:
        rows = conn.execute(
            """
            SELECT content_tokens, tokenizer_version
            FROM kb_chunk WHERE document_id = %s
            """,
            (uploaded.document.document_id,),
        ).fetchall()
    version = tokenizer_version(settings)
    assert all((row["content_tokens"] or "").strip() for row in rows)
    assert all(row["tokenizer_version"] == version for row in rows)
    stats = store.stats(document_id=uploaded.document.document_id)
    assert stats.total == len(uploaded.chunks)
    assert stats.current == len(uploaded.chunks)
    assert stats.pending == 0
    assert stats.empty == 0


@pytest.mark.integration
def test_version_bump_rebuilds() -> None:
    settings, ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"全文版本-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    store = PgFtsStore(ingestor.db, settings)
    store.backfill(document_id=uploaded.document.document_id)
    with ingestor.db.connection() as conn:
        conn.execute(
            """
            UPDATE kb_chunk
            SET tokenizer_version = 'old', content_tokens = 'placeholder'
            WHERE document_id = %s
            """,
            (uploaded.document.document_id,),
        )
        conn.commit()
    rebuilt = store.backfill(document_id=uploaded.document.document_id)
    assert rebuilt == len(uploaded.chunks)
    with ingestor.db.connection() as conn:
        rows = conn.execute(
            """
            SELECT content_tokens, tokenizer_version
            FROM kb_chunk WHERE document_id = %s
            """,
            (uploaded.document.document_id,),
        ).fetchall()
    version = tokenizer_version(settings)
    assert all(row["tokenizer_version"] == version for row in rows)
    assert all(row["content_tokens"] != "placeholder" for row in rows)
    assert all((row["content_tokens"] or "").strip() for row in rows)


@pytest.mark.integration
def test_search_matches_keyword() -> None:
    settings, ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"全文检索-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=FTS_DOC, uploaded_by="alice"
    )
    store = PgFtsStore(ingestor.db, settings)
    store.backfill(document_id=uploaded.document.document_id)
    hits = store.search(
        query="退款时效",
        knowledge_base_ids=[kb.knowledge_base_id],
        today=date(2026, 6, 1),
    )
    assert hits
    assert hits[0].rank == 1
    assert any("退款时效" in hit.heading for hit in hits)


@pytest.mark.integration
def test_search_filters_disabled_doc() -> None:
    settings, ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"全文停用-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=FTS_DOC, uploaded_by="alice"
    )
    store = PgFtsStore(ingestor.db, settings)
    store.backfill(document_id=uploaded.document.document_id)
    before = store.search(
        query="退款时效",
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
    after = store.search(
        query="退款时效",
        knowledge_base_ids=[kb.knowledge_base_id],
        today=date(2026, 6, 1),
    )
    assert after == []


@pytest.mark.integration
def test_search_empty_query_returns_empty() -> None:
    settings, ingestor = _open()
    store = PgFtsStore(ingestor.db, settings)
    assert store.search(query="") == []
    assert store.search(query="的了是在吗") == []
    assert store.search(query="& | !") == []
    assert store.search(query="退款", knowledge_base_ids=[]) == []
