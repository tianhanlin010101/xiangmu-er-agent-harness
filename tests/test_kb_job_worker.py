from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.config import load_settings
from agent_app.knowledge.embeddings import FakeEmbedder
from agent_app.knowledge.exceptions import ConfigError, DatabaseUnavailable
from agent_app.knowledge.factory import build_ingestor, build_job_store
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.job_store import PgKbJobStore
from agent_app.knowledge.worker import KbIndexWorker, KbWorker, resolve_source_path

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"


def _open_store() -> PgKbJobStore:
    from agent_app.config import load_settings

    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return build_job_store(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


def _delete_jobs(store: PgKbJobStore, *job_ids) -> None:
    with store._db.connection() as conn:
        for job_id in job_ids:
            conn.execute("DELETE FROM kb_job WHERE job_id = %s", (job_id,))
        conn.commit()


def _enqueue_index(store: PgKbJobStore, *, created_by: str = "worker-test") -> object:
    return store.enqueue(
        job_type="index",
        knowledge_base_id=None,
        payload={"document_id": str(uuid4())},
        created_by=created_by,
        max_attempts=3,
    )


def test_worker_rejects_bad_lease() -> None:
    class _NoDb:
        pass

    with pytest.raises(ConfigError, match="lease_seconds"):
        KbIndexWorker(_NoDb(), owner="w1", lease_seconds=0)  # type: ignore[arg-type]


def test_resolve_source_path_absolute_and_data_root(tmp_path: Path) -> None:
    abs_file = tmp_path / "a.md"
    abs_file.write_text("# a\n", encoding="utf-8")
    assert resolve_source_path(str(abs_file)) == abs_file
    rel = resolve_source_path("sub/b.md", data_root=str(tmp_path))
    assert rel == (tmp_path / "sub" / "b.md").resolve()


@pytest.mark.integration
def test_claim_one_at_a_time_second_stays_pending() -> None:
    store = _open_store()
    first = _enqueue_index(store)
    second = _enqueue_index(store)
    try:
        claimed = store.claim_next(owner="worker-a", job_type="index", lease_seconds=30)
        assert claimed is not None
        assert claimed.job_id == first.job_id
        assert claimed.status == "running"
        assert claimed.attempts == 1
        assert claimed.owner == "worker-a"

        pending = store.list(status="pending", job_type="index", limit=50)
        assert any(item.job_id == second.job_id for item in pending)
        assert all(item.job_id != first.job_id for item in pending)

        other = store.claim_next(owner="worker-b", job_type="index", lease_seconds=30)
        assert other is not None
        assert other.job_id == second.job_id
        assert other.owner == "worker-b"
    finally:
        _delete_jobs(store, first.job_id, second.job_id)


@pytest.mark.integration
def test_concurrent_claim_does_not_double_take() -> None:
    store = _open_store()
    job = _enqueue_index(store)
    results: list = []

    def _claim(owner: str) -> None:
        results.append(store.claim_next(owner=owner, job_type="index", lease_seconds=30))

    try:
        t1 = threading.Thread(target=_claim, args=("w-left",))
        t2 = threading.Thread(target=_claim, args=("w-right",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        taken = [item for item in results if item is not None]
        assert len(taken) == 1
        assert taken[0].job_id == job.job_id
        idle = [item for item in results if item is None]
        assert len(idle) == 1
    finally:
        _delete_jobs(store, job.job_id)


@pytest.mark.integration
def test_expired_lease_can_be_reclaimed() -> None:
    store = _open_store()
    job = _enqueue_index(store)
    try:
        claimed = store.claim_next(owner="old-owner", job_type="index", lease_seconds=60)
        assert claimed is not None
        with store._db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_job
                   SET lease_expires_at = now() - interval '1 second'
                 WHERE job_id = %s
                """,
                (job.job_id,),
            )
            conn.commit()
        recovered = store.claim_next(
            owner="new-owner", job_type="index", lease_seconds=60
        )
        assert recovered is not None
        assert recovered.job_id == job.job_id
        assert recovered.owner == "new-owner"
        assert recovered.attempts == 2
        assert recovered.status == "running"
    finally:
        _delete_jobs(store, job.job_id)


@pytest.mark.integration
def test_fail_retries_then_final_failed() -> None:
    store = _open_store()
    job = store.enqueue(
        job_type="index",
        payload={"document_id": str(uuid4())},
        created_by="worker-test",
        max_attempts=2,
    )
    try:
        first = store.claim_next(owner="w1", job_type="index", lease_seconds=30)
        assert first is not None
        retried = store.mark_failed(job.job_id, owner="w1", error="boom-1")
        assert retried is not None
        assert retried.status == "pending"
        assert retried.error == "boom-1"
        assert retried.owner == ""

        second = store.claim_next(owner="w1", job_type="index", lease_seconds=30)
        assert second is not None
        assert second.attempts == 2
        final = store.mark_failed(job.job_id, owner="w1", error="boom-2")
        assert final is not None
        assert final.status == "failed"
        assert final.error == "boom-2"
        assert final.finished_at is not None
    finally:
        _delete_jobs(store, job.job_id)


@pytest.mark.integration
def test_worker_once_processes_one_leaves_other_pending() -> None:
    store = _open_store()
    first = _enqueue_index(store)
    second = _enqueue_index(store)
    seen: list = []

    def _fake_index(job) -> None:
        seen.append(job.job_id)

    worker = KbIndexWorker(
        store,
        owner="once-worker",
        lease_seconds=30,
        renew=False,
        run_index=_fake_index,
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.job_id == first.job_id
        assert done.status == "succeeded"
        assert seen == [first.job_id]
        still = store.get(second.job_id)
        assert still is not None
        assert still.status == "pending"
    finally:
        _delete_jobs(store, first.job_id, second.job_id)


@pytest.mark.integration
def test_worker_failure_records_error_and_retries() -> None:
    store = _open_store()
    job = store.enqueue(
        job_type="index",
        payload={"document_id": str(uuid4())},
        created_by="worker-test",
        max_attempts=3,
    )

    def _boom(_job) -> None:
        raise RuntimeError("index blew up")

    worker = KbIndexWorker(
        store,
        owner="fail-worker",
        lease_seconds=30,
        renew=False,
        run_index=_boom,
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.status == "pending"
        assert "blew up" in done.error
        assert done.attempts == 1
        assert done.owner == ""
    finally:
        _delete_jobs(store, job.job_id)


@pytest.mark.integration
def test_renew_lease_extends_expiry() -> None:
    store = _open_store()
    job = _enqueue_index(store)
    try:
        claimed = store.claim_next(owner="renew-w", job_type="index", lease_seconds=10)
        assert claimed is not None
        assert claimed.lease_expires_at is not None
        before = claimed.lease_expires_at
        renewed = store.renew_lease(job.job_id, owner="renew-w", lease_seconds=120)
        assert renewed is not None
        assert renewed.lease_expires_at is not None
        assert renewed.lease_expires_at >= before + timedelta(seconds=50)
        lost = store.renew_lease(job.job_id, owner="other", lease_seconds=120)
        assert lost is None
    finally:
        _delete_jobs(store, job.job_id)


@pytest.mark.integration
def test_expired_at_max_attempts_becomes_failed_not_reclaimed() -> None:
    """max_attempts=1：领取后租约过期，再次领取不得执行，最终 failed。"""
    store = _open_store()
    job = store.enqueue(
        job_type="index",
        payload={"document_id": str(uuid4())},
        created_by="worker-test",
        max_attempts=1,
    )
    executed = 0

    def _should_not_run(_job) -> None:
        nonlocal executed
        executed += 1

    worker = KbIndexWorker(
        store,
        owner="max-attempt-w",
        lease_seconds=30,
        renew=False,
        run_index=_should_not_run,
    )
    try:
        first = store.claim_next(owner="owner-1", job_type="index", lease_seconds=30)
        assert first is not None
        assert first.attempts == 1
        with store._db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_job
                   SET lease_expires_at = now() - interval '1 second'
                 WHERE job_id = %s
                """,
                (job.job_id,),
            )
            conn.commit()

        again = store.claim_next(owner="owner-2", job_type="index", lease_seconds=30)
        assert again is None

        final = store.get(job.job_id)
        assert final is not None
        assert final.status == "failed"
        assert final.attempts == 1
        assert final.attempts <= final.max_attempts
        assert final.finished_at is not None
        assert final.owner == ""
        assert "max attempts" in final.error or final.error != ""

        # worker 也不应再执行该任务
        assert worker.run_once() is None
        assert executed == 0
    finally:
        _delete_jobs(store, job.job_id)


class _CountingDb:
    created = 0
    closed = 0

    def __init__(self) -> None:
        type(self).created += 1
        self.closed_flag = False

    def connection(self):  # pragma: no cover - unused in fake path
        raise AssertionError("fake indexer db should not be used")

    def close(self) -> None:
        if not self.closed_flag:
            type(self).closed += 1
            self.closed_flag = True


class _CountingEmbedder:
    closed = 0

    def embed(self, texts):
        return [[0.0] * 8 for _ in texts]

    def close(self) -> None:
        type(self).closed += 1


class _CountingWeaviate:
    closed = 0

    def upsert_many(self, payload, vectors):
        return True, []

    def close(self) -> None:
        type(self).closed += 1


def test_worker_reuses_indexer_and_closes_owned_resources(monkeypatch) -> None:
    builds: list[ChunkIndexer] = []

    def _fake_build_indexer(settings=None, **kwargs):
        db = kwargs.get("db") or _CountingDb()
        indexer = ChunkIndexer(
            db=db,
            settings=settings or load_settings(),
            embedder=_CountingEmbedder(),
            weaviate=_CountingWeaviate(),
        )
        builds.append(indexer)
        return indexer

    monkeypatch.setattr(
        "agent_app.knowledge.worker._database", lambda _settings: _CountingDb()
    )
    monkeypatch.setattr(
        "agent_app.knowledge.worker.build_indexer", _fake_build_indexer
    )
    _CountingDb.created = 0
    _CountingDb.closed = 0
    _CountingEmbedder.closed = 0
    _CountingWeaviate.closed = 0

    class _Store:
        def __init__(self) -> None:
            self.jobs = []
            self.pool_closed = False

        def claim_next(self, **_kwargs):
            if not self.jobs:
                return None
            return self.jobs.pop(0)

        def mark_succeeded(self, job_id, *, owner):
            from agent_app.knowledge.models import KbJob

            return KbJob(
                job_id=job_id,
                job_type="index",
                payload={"document_id": str(uuid4())},
                status="succeeded",
                attempts=1,
                max_attempts=3,
                created_by="t",
            )

        def mark_failed(self, job_id, *, owner, error):  # pragma: no cover
            raise AssertionError(error)

    from agent_app.knowledge.models import KbJob

    store = _Store()
    j1 = KbJob(
        job_id=uuid4(),
        job_type="index",
        payload={"document_id": str(uuid4())},
        status="running",
        attempts=1,
        max_attempts=3,
        owner="reuse-w",
    )
    j2 = KbJob(
        job_id=uuid4(),
        job_type="index",
        payload={"document_id": str(uuid4())},
        status="running",
        attempts=1,
        max_attempts=3,
        owner="reuse-w",
    )
    store.jobs = [j1, j2]

    calls = {"n": 0}

    def _index_pending(self, **_kwargs):
        calls["n"] += 1
        return None

    worker = KbIndexWorker(
        store,  # type: ignore[arg-type]
        owner="reuse-w",
        lease_seconds=30,
        renew=False,
    )
    # 走默认 _execute_index → _ensure_indexer，但 index_pending 打桩避免真查库
    monkeypatch.setattr(ChunkIndexer, "index_pending", _index_pending)

    assert worker.run_once() is not None
    assert worker.run_once() is not None
    assert len(builds) == 1
    assert _CountingDb.created == 1
    assert calls["n"] == 2
    assert _CountingDb.closed == 0

    worker.close()
    assert _CountingDb.closed == 1
    assert _CountingEmbedder.closed == 1
    assert _CountingWeaviate.closed == 1
    # 再次 close 幂等
    worker.close()
    assert _CountingDb.closed == 1


@pytest.mark.integration
def test_claim_ingest_and_index_by_created_order() -> None:
    store = _open_store()
    ingestor = build_ingestor(load_settings())
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="job-test",
        store_id="store-1",
        name=f"kb-claim-{uuid4().hex[:8]}",
    )
    ingest_job = store.enqueue(
        job_type="ingest",
        knowledge_base_id=kb.knowledge_base_id,
        payload={"source_path": str(REFUND), "uploaded_by": "tester"},
        created_by="worker-test",
    )
    index_job = store.enqueue(
        job_type="index",
        payload={"document_id": str(uuid4())},
        created_by="worker-test",
    )
    try:
        first = store.claim_next(
            owner="mix-w",
            job_types=("ingest", "index"),
            lease_seconds=30,
        )
        assert first is not None
        assert first.job_id == ingest_job.job_id
        assert first.job_type == "ingest"
        second = store.claim_next(
            owner="mix-w",
            job_types=("ingest", "index"),
            lease_seconds=30,
        )
        assert second is not None
        assert second.job_id == index_job.job_id
    finally:
        _delete_jobs(store, ingest_job.job_id, index_job.job_id)
        with store._db.connection() as conn:
            conn.execute(
                "DELETE FROM kb_knowledge_base WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.commit()


@pytest.mark.integration
def test_worker_ingest_with_callback_then_leaves_api_untouched() -> None:
    store = _open_store()
    ingestor = build_ingestor(load_settings())
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="job-test",
        store_id="store-1",
        name=f"kb-ingest-cb-{uuid4().hex[:8]}",
    )
    job = store.enqueue(
        job_type="ingest",
        knowledge_base_id=kb.knowledge_base_id,
        payload={"source_path": str(REFUND), "uploaded_by": "tester"},
        created_by="worker-test",
    )
    seen: list = []

    def _fake_ingest(item) -> None:
        seen.append(item.job_id)

    worker = KbWorker(
        store,
        owner="ingest-cb",
        lease_seconds=30,
        renew=False,
        run_ingest=_fake_ingest,
        job_types=("ingest",),
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.status == "succeeded"
        assert seen == [job.job_id]
    finally:
        _delete_jobs(store, job.job_id)
        with store._db.connection() as conn:
            conn.execute(
                "DELETE FROM kb_knowledge_base WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.commit()


@pytest.mark.integration
def test_worker_ingest_real_path_skips_vector() -> None:
    store = _open_store()
    settings = load_settings()
    work_ingestor = build_ingestor(settings)
    kb, _rule = work_ingestor.ensure_knowledge_base(
        tenant_id="job-test",
        store_id="store-1",
        name=f"kb-ingest-real-{uuid4().hex[:8]}",
    )
    job = store.enqueue(
        job_type="ingest",
        knowledge_base_id=kb.knowledge_base_id,
        payload={"source_path": str(REFUND), "uploaded_by": "tester"},
        created_by="worker-test",
    )
    # 与 job store 共用 db：worker 不得在 close 时关掉它
    worker = KbWorker(
        store,
        owner="ingest-real",
        lease_seconds=120,
        renew=False,
        settings=settings,
        ingestor=work_ingestor,
        job_types=("ingest",),
        skip_vector_on_ingest=True,
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.status == "succeeded"
        docs = work_ingestor.documents.list_for_kb(kb.knowledge_base_id)
        assert len(docs) >= 1
        worker.close()
        with store._db.connection() as conn:
            conn.execute("SELECT 1")
    finally:
        _delete_jobs(store, job.job_id)
        with store._db.connection() as conn:
            conn.execute(
                "DELETE FROM kb_chunk WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.execute(
                "DELETE FROM kb_document WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.execute(
                "DELETE FROM kb_ingest_run WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.execute(
                "DELETE FROM kb_chunk_rule WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.execute(
                "DELETE FROM kb_knowledge_base WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.commit()


@pytest.mark.integration
def test_worker_ingest_missing_file_retries() -> None:
    store = _open_store()
    settings = load_settings()
    work_ingestor = build_ingestor(settings)
    kb, _rule = work_ingestor.ensure_knowledge_base(
        tenant_id="job-test",
        store_id="store-1",
        name=f"kb-missing-{uuid4().hex[:8]}",
    )
    job = store.enqueue(
        job_type="ingest",
        knowledge_base_id=kb.knowledge_base_id,
        payload={
            "source_path": str(ROOT / "knowledge" / "no-such-file.md"),
            "uploaded_by": "tester",
        },
        created_by="worker-test",
        max_attempts=3,
    )
    worker = KbWorker(
        store,
        owner="ingest-missing",
        lease_seconds=30,
        renew=False,
        settings=settings,
        ingestor=work_ingestor,
        job_types=("ingest",),
        skip_vector_on_ingest=True,
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.status == "pending"
        assert "不存在" in done.error
        assert done.attempts == 1
    finally:
        _delete_jobs(store, job.job_id)
        with store._db.connection() as conn:
            conn.execute(
                "DELETE FROM kb_knowledge_base WHERE knowledge_base_id = %s",
                (kb.knowledge_base_id,),
            )
            conn.commit()


@pytest.mark.integration
def test_worker_default_path_with_fake_embedder_weaviate() -> None:
    """覆盖默认 _execute_index（非 run_index），用假 embedder/Weaviate。"""
    store = _open_store()
    settings = load_settings()
    job = store.enqueue(
        job_type="index",
        payload={"document_id": str(uuid4())},
        created_by="worker-test",
        max_attempts=2,
    )

    class _MemWeaviate:
        def __init__(self) -> None:
            self.closed = False
            self.upserts = 0

        def upsert_many(self, payload, vectors):
            self.upserts += 1
            return True, []

        def close(self) -> None:
            self.closed = True

    wv = _MemWeaviate()
    # 注入 indexer：与 job store 共用 db，worker 不得在 close 时关掉它
    indexer = ChunkIndexer(
        db=store._db,
        settings=settings,
        embedder=FakeEmbedder(dim=settings.embedding_dim),
        weaviate=wv,
    )
    worker = KbIndexWorker(
        store,
        owner="real-path-w",
        lease_seconds=30,
        renew=False,
        indexer=indexer,
    )
    try:
        done = worker.run_once()
        assert done is not None
        assert done.status == "succeeded"
        # 无 pending chunk 时 index_pending 仍成功返回；确认走了默认 indexer 路径
        assert worker.indexer is indexer
        worker.close()
        # 外部注入：worker.close 不得关 weaviate，也不得关 job store 连接池
        assert wv.closed is False
        with store._db.connection() as conn:
            conn.execute("SELECT 1")
    finally:
        wv.close()
        _delete_jobs(store, job.job_id)

