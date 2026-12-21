from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.knowledge.exceptions import ConfigError, DatabaseUnavailable
from agent_app.knowledge.factory import build_ingestor, build_job_store
from agent_app.knowledge.job_store import PgKbJobStore, validate_job_payload

_ROOT = Path(__file__).resolve().parents[1]
_ENQUEUE_SCRIPT = _ROOT / "scripts" / "enqueue_kb_job.py"


def _run_enqueue_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(_ENQUEUE_SCRIPT), *args],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(_ROOT),
        env=env,
    )


def test_validate_ingest_payload_requires_path_and_uploader() -> None:
    with pytest.raises(ConfigError, match="source_path"):
        validate_job_payload("ingest", {"uploaded_by": "admin"})
    with pytest.raises(ConfigError, match="uploaded_by"):
        validate_job_payload("ingest", {"source_path": "knowledge/a.md"})
    cleaned = validate_job_payload(
        "ingest",
        {"source_path": " knowledge/a.md ", "uploaded_by": " admin "},
    )
    assert cleaned["source_path"] == "knowledge/a.md"
    assert cleaned["uploaded_by"] == "admin"


def test_validate_rejects_file_body_fields() -> None:
    with pytest.raises(ConfigError, match="正文"):
        validate_job_payload(
            "ingest",
            {
                "source_path": "knowledge/a.md",
                "uploaded_by": "admin",
                "content": "# huge markdown",
            },
        )


def test_validate_rejects_doc_key_and_version_label_in_payload() -> None:
    with pytest.raises(ConfigError, match="frontmatter"):
        validate_job_payload(
            "ingest",
            {
                "source_path": "knowledge/a.md",
                "uploaded_by": "admin",
                "doc_key": "refund",
            },
        )
    with pytest.raises(ConfigError, match="version_label"):
        validate_job_payload(
            "ingest",
            {
                "source_path": "knowledge/a.md",
                "uploaded_by": "admin",
                "version_label": "v1",
            },
        )


def test_enqueue_cli_rejects_doc_key_and_omits_from_help() -> None:
    # 子进程跑真实脚本，避免把 scripts/ 当包导入（Linux CI 会 ModuleNotFoundError）。
    help_proc = _run_enqueue_cli(["enqueue", "--help"])
    assert help_proc.returncode == 0
    help_text = help_proc.stdout or ""
    assert "--doc-key" not in help_text
    assert "--version-label" not in help_text

    bad_proc = _run_enqueue_cli(
        [
            "enqueue",
            "--type",
            "ingest",
            "--kb-id",
            str(uuid4()),
            "--path",
            "knowledge/a.md",
            "--doc-key",
            "refund",
        ]
    )
    assert bad_proc.returncode == 2  # argparse 未知参数
    err = bad_proc.stderr or ""
    assert "doc-key" in err or "unrecognized" in err.lower()


def test_validate_index_needs_document_or_kb() -> None:
    with pytest.raises(ConfigError, match="document_id"):
        validate_job_payload("index", {})
    cleaned = validate_job_payload("index", {"document_id": str(uuid4())})
    assert "document_id" in cleaned


def test_enqueue_ingest_rejects_missing_kb_id() -> None:
    class _NoDb:
        def connection(self):  # pragma: no cover
            raise AssertionError("缺 knowledge_base_id 时不应访问数据库")

    store = PgKbJobStore(_NoDb())
    with pytest.raises(ConfigError, match="knowledge_base_id"):
        store.enqueue(
            job_type="ingest",
            knowledge_base_id=None,
            payload={
                "source_path": "knowledge/a.md",
                "uploaded_by": "tester",
            },
            created_by="tester",
        )


def _open_store():
    from agent_app.config import load_settings

    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return build_job_store(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


def _open_ingestor():
    from agent_app.config import load_settings

    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return build_ingestor(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


def _delete_jobs(store: PgKbJobStore, *job_ids) -> None:
    with store._db.connection() as conn:
        for job_id in job_ids:
            conn.execute("DELETE FROM kb_job WHERE job_id = %s", (job_id,))
        conn.commit()


def _delete_kb(store: PgKbJobStore, kb_id) -> None:
    """先删任务再删知识库，避免留下 pending / 空 kb 引用。"""
    with store._db.connection() as conn:
        conn.execute("DELETE FROM kb_job WHERE knowledge_base_id = %s", (kb_id,))
        conn.execute(
            "DELETE FROM kb_knowledge_base WHERE knowledge_base_id = %s",
            (kb_id,),
        )
        conn.commit()


@pytest.mark.integration
def test_enqueue_and_get_persist() -> None:
    store = _open_store()
    ingestor = _open_ingestor()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="job-test",
        store_id="store-1",
        name=f"kb-job-{uuid4().hex[:8]}",
    )
    job_id = None
    try:
        job = store.enqueue(
            job_type="ingest",
            knowledge_base_id=kb.knowledge_base_id,
            payload={
                "source_path": "knowledge/refund-policy.md",
                "uploaded_by": "tester",
            },
            created_by="tester",
        )
        job_id = job.job_id
        assert job.status == "pending"
        assert job.attempts == 0
        assert job.knowledge_base_id == kb.knowledge_base_id
        assert job.payload["source_path"] == "knowledge/refund-policy.md"
        loaded = store.get(job.job_id)
        assert loaded is not None
        assert loaded.job_id == job.job_id
        assert loaded.status == "pending"
        listed = store.list(
            knowledge_base_id=kb.knowledge_base_id,
            status="pending",
            job_type="ingest",
            limit=20,
        )
        assert any(item.job_id == job.job_id for item in listed)
    finally:
        if job_id is not None:
            _delete_jobs(store, job_id)
        _delete_kb(store, kb.knowledge_base_id)
        leftover = store.list(
            knowledge_base_id=kb.knowledge_base_id,
            status="pending",
            limit=20,
        )
        assert leftover == []


@pytest.mark.integration
def test_schema_includes_kb_job() -> None:
    store = _open_store()
    store._db.ensure_schema()
    with store._db.connection() as conn:
        row = conn.execute(
            """
            SELECT count(*) AS n FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'kb_job'
            """
        ).fetchone()
        check = conn.execute(
            """
            SELECT pg_get_constraintdef(oid) AS def
            FROM pg_constraint
            WHERE conname = 'kb_job_ingest_requires_kb'
            """
        ).fetchone()
    assert int(row["n"]) == 1
    assert check is not None
    assert "ingest" in check["def"]


@pytest.mark.integration
def test_ingest_rejects_unknown_kb_id() -> None:
    store = _open_store()
    missing = uuid4()
    with pytest.raises(ConfigError, match="无效或不存在"):
        store.enqueue(
            job_type="ingest",
            knowledge_base_id=missing,
            payload={
                "source_path": "knowledge/refund-policy.md",
                "uploaded_by": "tester",
            },
            created_by="tester",
        )
    assert store.list(knowledge_base_id=missing, limit=20) == []


@pytest.mark.integration
def test_index_enqueue_with_document_id_cleans_up() -> None:
    store = _open_store()
    doc_id = uuid4()
    job = store.enqueue(
        job_type="index",
        knowledge_base_id=None,
        payload={"document_id": str(doc_id)},
        created_by="tester",
    )
    try:
        assert job.job_type == "index"
        assert job.payload["document_id"] == str(doc_id)
        assert job.knowledge_base_id is None
        assert job.status == "pending"
    finally:
        _delete_jobs(store, job.job_id)
        assert store.get(job.job_id) is None
