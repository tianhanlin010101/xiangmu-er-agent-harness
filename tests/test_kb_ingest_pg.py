from __future__ import annotations

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import ConfigError, DatabaseUnavailable, RuleInvalid
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.ingestion import format_batch_summary
from agent_app.knowledge.rule_store import default_rule
from agent_app.knowledge.validation import content_sha256

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"


def _open():
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return build_ingestor(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


def _counts(ingestor, kb_id):
    with ingestor.db.connection() as conn:
        docs = conn.execute(
            "SELECT count(*) AS n FROM kb_document WHERE knowledge_base_id = %s",
            (kb_id,),
        ).fetchone()["n"]
        chunks = conn.execute(
            "SELECT count(*) AS n FROM kb_chunk WHERE knowledge_base_id = %s",
            (kb_id,),
        ).fetchone()["n"]
        runs = conn.execute(
            "SELECT count(*) AS n FROM kb_ingest_run WHERE knowledge_base_id = %s",
            (kb_id,),
        ).fetchone()["n"]
    return int(docs), int(chunks), int(runs)


def _write_md(path: Path, title: str, body: str, extra: str = "") -> None:
    lines = ["---", f"title: {title}"]
    if extra:
        lines.append(extra)
    lines.extend(["---", "", f"# {title}", "", body, ""])
    path.write_text("\n".join(lines), encoding="utf-8")


@pytest.mark.integration
def test_schema_is_idempotent() -> None:
    ingestor = _open()
    ingestor.db.ensure_schema()
    ingestor.db.ensure_schema()
    with ingestor.db.connection() as conn:
        names = {
            row["tablename"]
            for row in conn.execute(
                """
                SELECT tablename FROM pg_tables
                WHERE schemaname = 'public' AND tablename LIKE 'kb_%'
                """
            ).fetchall()
        }
        cols = {
            row["column_name"]
            for row in conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'kb_document'
                """
            ).fetchall()
        }
        defn = conn.execute(
            """
            SELECT pg_get_constraintdef(oid) AS def
            FROM pg_constraint
            WHERE conname = 'kb_ingest_run_status_check'
            """
        ).fetchone()["def"]
        rule_cols = {
            row["column_name"]
            for row in conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'kb_chunk_rule'
                """
            ).fetchall()
        }
        chunk_cols = {
            row["column_name"]
            for row in conn.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'kb_chunk'
                """
            ).fetchall()
        }
        vector_check = conn.execute(
            """
            SELECT pg_get_constraintdef(oid) AS def
            FROM pg_constraint
            WHERE conname = 'kb_chunk_vector_status_check'
            """
        ).fetchone()["def"]
    assert {
        "kb_knowledge_base",
        "kb_chunk_rule",
        "kb_document",
        "kb_chunk",
        "kb_ingest_run",
    } <= names
    assert {"uploaded_by", "lifecycle_status", "version_label"} <= cols
    assert "enabled" not in cols
    assert "needs_review" not in defn
    assert "failed" in defn
    assert "skipped" not in defn
    assert "mode" in rule_cols
    assert "version" not in rule_cols
    assert "is_current" not in rule_cols
    assert "splitter" not in rule_cols
    assert {
        "embed_attempts",
        "last_error",
        "next_attempt_at",
        "embedded_at",
        "vector_updated_at",
        "content_tokens",
        "tokenizer_version",
        "fts",
    } <= chunk_cols
    assert "indexing" in vector_check
    assert "pending" in vector_check


@pytest.mark.integration
def test_upload_twice_creates_two_documents() -> None:
    ingestor = _open()
    kb, rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"独立-{uuid4().hex[:8]}"
    )
    first = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    second = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="bob"
    )
    assert first.status == "inserted"
    assert second.status == "inserted"
    expected_vector = "pending" if ingestor.vector_enabled else "skipped"
    assert all(chunk.vector_status == expected_vector for chunk in first.chunks)
    assert first.document.document_id != second.document.document_id
    assert first.document.lifecycle_status == "active"
    assert second.document.lifecycle_status == "active"
    assert first.document.uploaded_by == "alice"
    assert second.document.uploaded_by == "bob"
    docs = ingestor.documents.list_for_kb(kb.knowledge_base_id)
    assert len(docs) == 2
    chunks = first.chunks
    assert 8 <= len(chunks) <= 12
    assert chunks[0].rule_snapshot["chunk_size"] == rule.chunk_size
    for item in chunks:
        assert item.content_hash == content_sha256(item.content)
        assert item.rule_id == rule.rule_id


@pytest.mark.integration
def test_failed_upload_does_not_write_or_touch_old(tmp_path: Path) -> None:
    ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"原子-{uuid4().hex[:8]}"
    )
    first = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert first.status == "inserted"
    before = _counts(ingestor, kb.knowledge_base_id)
    old_ids = {item.document_id for item in ingestor.documents.list_for_kb(kb.knowledge_base_id)}
    old_chunks = ingestor.chunks.list_for_document(first.document.document_id)

    huge = "| " + ("宽" * 1200) + " | 尾 |"
    table = "\n".join(["| A | B |", "|---|---|", huge])
    bad = tmp_path / "bad.md"
    _write_md(bad, "超长表", "## 超长\n\n" + table, extra='doc_key: bad-table\nversion_label: "x"')
    failed = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=bad, uploaded_by="alice"
    )
    assert failed.status == "failed"
    assert "超过最大块" in failed.error
    assert _counts(ingestor, kb.knowledge_base_id)[0] == before[0]
    assert {item.document_id for item in ingestor.documents.list_for_kb(kb.knowledge_base_id)} == old_ids
    assert [
        item.content_hash for item in ingestor.chunks.list_for_document(first.document.document_id)
    ] == [item.content_hash for item in old_chunks]
    with ingestor.db.connection() as conn:
        row = conn.execute(
            "SELECT status, document_id, source_uri FROM kb_ingest_run WHERE run_id = %s",
            (failed.run_id,),
        ).fetchone()
    assert row["status"] == "failed"
    assert row["document_id"] is None
    assert "bad.md" in row["source_uri"]


@pytest.mark.integration
def test_chunk_insert_failure_rolls_back(monkeypatch) -> None:
    ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"回滚-{uuid4().hex[:8]}"
    )
    original = ingestor.chunks.insert

    def boom(*args, **kwargs):
        raise RuntimeError("第2块插入失败")

    monkeypatch.setattr(ingestor.chunks, "insert", boom)
    with pytest.raises(RuntimeError, match="第2块"):
        ingestor.ingest_file(
            kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
        )
    docs, chunks, _runs = _counts(ingestor, kb.knowledge_base_id)
    assert docs == 0
    assert chunks == 0
    monkeypatch.setattr(ingestor.chunks, "insert", original)


@pytest.mark.integration
def test_batch_isolates_and_cli_exit_3(tmp_path: Path) -> None:
    ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"批量-{uuid4().hex[:8]}"
    )
    _write_md(tmp_path / "ok-a.md", "正常甲", "这是一篇正常文档，说明退款审核通过后原路返回。")
    huge = "| " + ("宽" * 1200) + " | 尾 |"
    table = "\n".join(["| A | B |", "|---|---|", huge])
    _write_md(tmp_path / "bad.md", "坏表", "## 超长\n\n" + table)
    _write_md(tmp_path / "ok-b.md", "正常乙", "这是另一篇正常文档，仓库签收后退款。")
    results = ingestor.ingest_path(
        kb_id=kb.knowledge_base_id, path=tmp_path, uploaded_by="alice"
    )
    assert sum(1 for item in results if item.status == "inserted") == 2
    assert sum(1 for item in results if item.status == "failed") == 1
    assert "failed 1" in format_batch_summary(results)
    assert "失败：" in format_batch_summary(results)
    spec = importlib.util.spec_from_file_location(
        "ingest_kb_cli", ROOT / "scripts" / "ingest_kb.py"
    )
    cli = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(cli)
    assert (
        cli.main(
            [
                "--kb-id",
                str(kb.knowledge_base_id),
                "--path",
                str(tmp_path),
                "--by",
                "alice",
                "--no-index",
            ]
        )
        == 3
    )


@pytest.mark.integration
def test_dry_run_and_config_errors() -> None:
    ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"dry-{uuid4().hex[:8]}"
    )
    before = _counts(ingestor, kb.knowledge_base_id)
    result = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice", dry_run=True
    )
    assert result.status == "dry-run"
    assert result.chunks
    assert _counts(ingestor, kb.knowledge_base_id) == before
    with pytest.raises(ConfigError, match="上传人"):
        ingestor.ingest_file(kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="  ")
    with pytest.raises(ConfigError, match="tenant"):
        ingestor.ingest_file(
            kb_id=kb.knowledge_base_id,
            file=REFUND,
            uploaded_by="alice",
            tenant_id="other",
        )


@pytest.mark.integration
def test_frontmatter_tenant_is_ignored() -> None:
    ingestor = _open()
    tenant = f"kb-{uuid4().hex[:8]}"
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id=tenant, store_id="store-1", name="忽略frontmatter"
    )
    result = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert result.status == "inserted"
    assert result.document.tenant_id == tenant


@pytest.mark.integration
def test_one_rule_per_kb_and_default_mode() -> None:
    ingestor = _open()
    kb, rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"规则-{uuid4().hex[:8]}"
    )
    again, same = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=kb.name
    )
    assert again.knowledge_base_id == kb.knowledge_base_id
    assert same.rule_id == rule.rule_id
    assert rule.mode == "default"
    assert rule.chunk_size == 500
    with ingestor.db.connection() as conn:
        n = conn.execute(
            "SELECT count(*) AS n FROM kb_chunk_rule WHERE knowledge_base_id = %s",
            (kb.knowledge_base_id,),
        ).fetchone()["n"]
    assert int(n) == 1
    with pytest.raises(ConfigError, match="update_kb_rule"):
        ingestor.ensure_knowledge_base(
            tenant_id="demo",
            store_id="store-1",
            name=kb.name,
            mode="custom",
            chunk_size=600,
        )
    with pytest.raises(RuleInvalid, match="只能有一条规则"):
        ingestor.rules.insert(default_rule(kb.knowledge_base_id))


@pytest.mark.integration
def test_custom_create_and_update_rule_does_not_recut_old() -> None:
    ingestor = _open()
    kb, rule = ingestor.ensure_knowledge_base(
        tenant_id="demo",
        store_id="store-1",
        name=f"自定义-{uuid4().hex[:8]}",
        mode="custom",
        chunk_size=400,
        updated_by="alice",
    )
    assert rule.mode == "custom"
    assert rule.chunk_size == 400
    first = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    assert first.status == "inserted"
    old_snapshot = first.chunks[0].rule_snapshot
    assert old_snapshot["chunk_size"] == 400
    old_ids = [item.chunk_id for item in first.chunks]
    updated = ingestor.rules.update_current(
        kb.knowledge_base_id, chunk_size=600, updated_by="bob"
    )
    assert updated.rule_id == rule.rule_id
    assert updated.mode == "custom"
    assert updated.chunk_size == 600
    second = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="bob"
    )
    assert second.status == "inserted"
    assert second.chunks[0].rule_snapshot["chunk_size"] == 600
    still = ingestor.chunks.list_for_document(first.document.document_id)
    assert [item.chunk_id for item in still] == old_ids
    assert still[0].rule_snapshot["chunk_size"] == 400
    assert first.document.lifecycle_status == "active"
    assert second.document.lifecycle_status == "active"
