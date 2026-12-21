"""知识库异步 worker：领取并执行 ingest / index。

阶段 4：复用 Ingestor（解析/切块/入库）与 ChunkIndexer；入库成功后按现有规则做 FTS/向量。
文件访问：payload 只含路径；worker 与入队方须能看到同一本地路径或共享卷（可用环境变量
KB_DATA_ROOT 作为相对路径根）。不改 API，不引入 Redis/Celery。
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence
from uuid import UUID

from agent_app.config import Settings, load_settings
from agent_app.knowledge.exceptions import ConfigError, KnowledgeError, WeaviateUnavailable
from agent_app.knowledge.factory import (
    Database,
    _database,
    build_indexer,
    build_ingestor,
    build_job_store,
    open_weaviate,
)
from agent_app.knowledge.fts_store import PgFtsStore
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.ingestion import Ingestor
from agent_app.knowledge.job_store import PgKbJobStore
from agent_app.knowledge.models import KB_JOB_TYPES, KbJob

logger = logging.getLogger(__name__)

DEFAULT_JOB_TYPES: tuple[str, ...] = KB_JOB_TYPES


def default_owner_id() -> str:
    return f"kb-worker-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def resolve_source_path(source_path: str, *, data_root: str | None = None) -> Path:
    """把任务里的相对路径解析为本地可读路径。"""
    text = (source_path or "").strip()
    if not text:
        raise ConfigError("ingest 任务缺少 source_path")
    path = Path(text)
    if path.is_absolute():
        return path
    root = (data_root if data_root is not None else os.environ.get("KB_DATA_ROOT", "")).strip()
    if root:
        return (Path(root) / path).resolve()
    return path.resolve()


def close_indexer_clients(indexer: ChunkIndexer) -> None:
    """只关 Weaviate / embedding，不关 Database（可能与 ingestor 共享）。"""
    weaviate = getattr(indexer, "weaviate", None)
    if weaviate is not None:
        closer = getattr(weaviate, "close", None)
        if callable(closer):
            closer()
    embedder = getattr(indexer, "embedder", None)
    if embedder is not None:
        closer = getattr(embedder, "close", None)
        if callable(closer):
            closer()


def close_indexer(indexer: ChunkIndexer) -> None:
    """关闭 indexer 的客户端与其 Database 连接池。"""
    close_indexer_clients(indexer)
    db = getattr(indexer, "db", None)
    if db is not None:
        closer = getattr(db, "close", None)
        if callable(closer):
            closer()


@dataclass
class WorkerResult:
    processed: int = 0
    succeeded: int = 0
    failed: int = 0
    retried: int = 0
    idle_rounds: int = 0


class KbWorker:
    """单任务串行：一次只 claim 一条；可选续租线程；复用 ingestor/indexer。"""

    def __init__(
        self,
        store: PgKbJobStore,
        *,
        owner: str,
        lease_seconds: float = 60,
        poll_seconds: float = 1.0,
        index_limit: int = 1000,
        job_types: Sequence[str] = DEFAULT_JOB_TYPES,
        run_index: Callable[[KbJob], Any] | None = None,
        run_ingest: Callable[[KbJob], Any] | None = None,
        renew: bool = True,
        settings: Settings | None = None,
        indexer: ChunkIndexer | None = None,
        ingestor: Ingestor | None = None,
        data_root: str | None = None,
        skip_vector_on_ingest: bool = False,
    ) -> None:
        self._store = store
        self._owner = (owner or "").strip() or default_owner_id()
        if lease_seconds <= 0:
            raise ConfigError("lease_seconds 必须 > 0")
        if poll_seconds <= 0:
            raise ConfigError("poll_seconds 必须 > 0")
        if index_limit < 1:
            raise ConfigError("index_limit 必须 >= 1")
        types = tuple(str(item).strip() for item in job_types if str(item).strip())
        if not types:
            raise ConfigError("job_types 不能为空")
        bad = sorted({item for item in types if item not in KB_JOB_TYPES})
        if bad:
            raise ConfigError(f"无效任务类型：{', '.join(bad)}")
        self._job_types = types
        self._lease_seconds = lease_seconds
        self._poll_seconds = poll_seconds
        self._index_limit = index_limit
        self._run_index = run_index
        self._run_ingest = run_ingest
        self._renew = renew
        self._settings = settings
        self._indexer = indexer
        self._ingestor = ingestor
        self._data_root = data_root
        self._skip_vector_on_ingest = skip_vector_on_ingest
        self._work_db: Database | None = None
        # 外部注入的资源不由 worker 关闭，避免误关 job store 连接池。
        self._owns_work_db = (
            indexer is None
            and ingestor is None
            and run_index is None
            and run_ingest is None
        )
        self._stop = threading.Event()
        self._closed = False

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def indexer(self) -> ChunkIndexer | None:
        return self._indexer

    @property
    def ingestor(self) -> Ingestor | None:
        return self._ingestor

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        """释放 worker 自建工作资源；不关闭 job store。"""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._owns_work_db:
            if self._indexer is not None:
                close_indexer_clients(self._indexer)
            db = self._work_db
            if db is None and self._ingestor is not None:
                db = self._ingestor.db
            if db is None and self._indexer is not None:
                db = self._indexer.db
            if db is not None:
                closer = getattr(db, "close", None)
                if callable(closer):
                    closer()
            self._work_db = None
            self._indexer = None
            self._ingestor = None

    def run_forever(self) -> WorkerResult:
        result = WorkerResult()
        try:
            while not self._stop.is_set():
                handled = self.run_once()
                if handled is None:
                    result.idle_rounds += 1
                    self._stop.wait(self._poll_seconds)
                    continue
                result.processed += 1
                if handled.status == "succeeded":
                    result.succeeded += 1
                elif handled.status == "failed":
                    result.failed += 1
                elif handled.status == "pending":
                    result.retried += 1
        finally:
            self.close()
        return result

    def run_once(self) -> KbJob | None:
        """领取并处理至多一条任务；无任务返回 None。"""
        if self._closed:
            raise ConfigError("worker 已关闭")
        job = self._store.claim_next(
            owner=self._owner,
            job_types=self._job_types,
            lease_seconds=self._lease_seconds,
        )
        if job is None:
            return None
        logger.info(
            "event=kb_job_claimed job_id=%s job_type=%s attempts=%s/%s",
            job.job_id,
            job.job_type,
            job.attempts,
            job.max_attempts,
        )
        stop_renew = threading.Event()
        renewer: threading.Thread | None = None
        if self._renew:
            renewer = threading.Thread(
                target=self._renew_loop,
                args=(job.job_id, stop_renew),
                name="kb-job-lease",
                daemon=True,
            )
            renewer.start()
        try:
            if job.job_type == "ingest":
                self._execute_ingest(job)
            elif job.job_type == "index":
                self._execute_index(job)
            else:
                raise ConfigError(f"不支持的任务类型：{job.job_type}")
            done = self._store.mark_succeeded(job.job_id, owner=self._owner)
            if done is None:
                logger.warning(
                    "event=kb_job_succeed_lost job_id=%s owner=%s",
                    job.job_id,
                    self._owner,
                )
                return self._store.get(job.job_id)
            logger.info(
                "event=kb_job_succeeded job_id=%s job_type=%s",
                job.job_id,
                job.job_type,
            )
            return done
        except Exception as exc:  # noqa: BLE001
            message = str(exc) or exc.__class__.__name__
            logger.exception(
                "event=kb_job_failed job_id=%s error=%s", job.job_id, message
            )
            failed = self._store.mark_failed(
                job.job_id, owner=self._owner, error=message
            )
            return failed or self._store.get(job.job_id)
        finally:
            stop_renew.set()
            if renewer is not None:
                renewer.join(timeout=1.0)

    def _renew_loop(self, job_id: UUID, stop: threading.Event) -> None:
        interval = max(1.0, self._lease_seconds / 3)
        while not stop.wait(interval):
            renewed = self._store.renew_lease(
                job_id,
                owner=self._owner,
                lease_seconds=self._lease_seconds,
            )
            if renewed is None:
                logger.warning(
                    "event=kb_job_renew_miss job_id=%s owner=%s",
                    job_id,
                    self._owner,
                )
                return
            logger.debug("event=kb_job_lease_renewed job_id=%s", job_id)

    def _settings_or_load(self) -> Settings:
        if self._settings is not None:
            return self._settings
        self._settings = load_settings()
        return self._settings

    def _ensure_work_db(self) -> Database:
        if self._work_db is not None:
            return self._work_db
        if self._ingestor is not None:
            return self._ingestor.db
        if self._indexer is not None:
            return self._indexer.db
        if not self._owns_work_db:
            raise ConfigError("未配置工作数据库（请注入 ingestor/indexer 或由 worker 自建）")
        self._work_db = _database(self._settings_or_load())
        return self._work_db

    def _ensure_ingestor(self) -> Ingestor:
        if self._ingestor is not None:
            return self._ingestor
        self._ingestor = build_ingestor(
            self._settings_or_load(), db=self._ensure_work_db()
        )
        return self._ingestor

    def _ensure_indexer(self, *, connect_vector: bool = True) -> ChunkIndexer:
        if self._indexer is not None:
            return self._indexer
        db = None
        if (
            self._owns_work_db
            or self._work_db is not None
            or self._ingestor is not None
        ):
            db = self._ensure_work_db()
        settings = self._settings_or_load()
        # 压测栈可开 KB_WORKER_FAKE_EMBEDDING=1，用假向量 + 真 Weaviate，避免依赖外部 embedding API。
        fake = os.environ.get("KB_WORKER_FAKE_EMBEDDING", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if fake and connect_vector:
            from agent_app.knowledge.embeddings import FakeEmbedder

            store = open_weaviate(settings)
            store.ensure_collection()
            self._indexer = ChunkIndexer(
                db=db if db is not None else self._ensure_work_db(),
                settings=settings,
                embedder=FakeEmbedder(dim=settings.embedding_dim),
                weaviate=store,
            )
            return self._indexer
        self._indexer = build_indexer(
            settings,
            db=db,
            connect_vector=connect_vector,
        )
        return self._indexer

    def _execute_index(self, job: KbJob) -> None:
        if self._run_index is not None:
            self._run_index(job)
            return
        document_id = _optional_uuid(job.payload.get("document_id"))
        kb_id = job.knowledge_base_id or _optional_uuid(
            job.payload.get("knowledge_base_id")
        )
        if document_id is None and kb_id is None:
            raise ConfigError("index 任务缺少 document_id 与 knowledge_base_id")
        indexer = self._ensure_indexer(connect_vector=True)
        indexer.index_pending(
            knowledge_base_id=kb_id,
            document_id=document_id,
            limit=self._index_limit,
        )

    def _execute_ingest(self, job: KbJob) -> None:
        if self._run_ingest is not None:
            self._run_ingest(job)
            return
        if job.knowledge_base_id is None:
            raise ConfigError("ingest 任务必须提供 knowledge_base_id")
        source_path = str(job.payload.get("source_path") or "").strip()
        uploaded_by = str(job.payload.get("uploaded_by") or job.created_by or "").strip()
        if not uploaded_by:
            raise ConfigError("ingest 任务必须提供 uploaded_by")
        path = resolve_source_path(source_path, data_root=self._data_root)
        if not path.exists():
            raise ConfigError(
                f"源路径不存在：{path}。"
                "本地请使用可访问路径；容器请挂载共享卷，或设置 KB_DATA_ROOT。"
            )
        ingestor = self._ensure_ingestor()
        results = ingestor.ingest_path(
            kb_id=job.knowledge_base_id,
            path=path,
            uploaded_by=uploaded_by,
        )
        failures = [item for item in results if item.status == "failed"]
        if failures:
            detail = failures[0].error or "ingest failed"
            raise KnowledgeError(detail)
        self._post_ingest_index(results)

    def _post_ingest_index(self, results) -> None:
        """入库后按现有脚本规则：FTS backfill + 可选向量 index_pending。"""
        settings = self._settings_or_load()
        db = self._ensure_work_db()
        indexer: ChunkIndexer | None = None
        if not self._skip_vector_on_ingest and settings.embedding_enabled:
            try:
                indexer = self._ensure_indexer(connect_vector=True)
            except WeaviateUnavailable as exc:
                logger.warning("event=kb_ingest_vector_skip error=%s", exc)
                indexer = None
            except Exception as exc:  # noqa: BLE001
                logger.warning("event=kb_ingest_vector_skip error=%s", exc)
                indexer = None
        fts = PgFtsStore(db, settings)
        for result in results:
            if result.status != "inserted" or result.document is None:
                continue
            document_id = result.document.document_id
            try:
                fts.backfill(document_id=document_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "event=kb_ingest_fts_failed document_id=%s error=%s",
                    document_id,
                    exc,
                )
            if indexer is None:
                continue
            try:
                indexed = indexer.index_pending(
                    document_id=document_id, limit=self._index_limit
                )
                if indexed.failed:
                    logger.warning(
                        "event=kb_ingest_vector_partial document_id=%s failed=%s",
                        document_id,
                        indexed.failed,
                    )
            except WeaviateUnavailable as exc:
                logger.warning(
                    "event=kb_ingest_vector_skip document_id=%s error=%s",
                    document_id,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "event=kb_ingest_vector_failed document_id=%s error=%s",
                    document_id,
                    exc,
                )


# 兼容阶段 3 名称
KbIndexWorker = KbWorker


def _optional_uuid(value: Any) -> UUID | None:
    text = str(value or "").strip()
    if not text:
        return None
    return UUID(text)


def build_index_worker(
    settings: Settings | None = None,
    *,
    owner: str = "",
    lease_seconds: float = 60,
    poll_seconds: float = 1.0,
    index_limit: int = 1000,
    renew: bool = True,
    run_index: Callable[[KbJob], Any] | None = None,
    run_ingest: Callable[[KbJob], Any] | None = None,
    indexer: ChunkIndexer | None = None,
    ingestor: Ingestor | None = None,
    job_types: Sequence[str] = DEFAULT_JOB_TYPES,
    data_root: str | None = None,
    skip_vector_on_ingest: bool = False,
) -> KbWorker:
    resolved = settings if settings is not None else load_settings()
    store = build_job_store(resolved)
    return KbWorker(
        store,
        owner=owner or default_owner_id(),
        lease_seconds=lease_seconds,
        poll_seconds=poll_seconds,
        index_limit=index_limit,
        run_index=run_index,
        run_ingest=run_ingest,
        renew=renew,
        settings=resolved,
        indexer=indexer,
        ingestor=ingestor,
        job_types=job_types,
        data_root=data_root,
        skip_vector_on_ingest=skip_vector_on_ingest,
    )


build_kb_worker = build_index_worker


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description=(
            "知识库 worker：异步执行 ingest/index。"
            "源文件须对本进程可见（同机路径或共享卷 / KB_DATA_ROOT）。"
        )
    )
    parser.add_argument("--once", action="store_true", help="最多处理一条后退出")
    parser.add_argument("--owner", default="", help="worker 标识；默认自动生成")
    parser.add_argument("--lease-seconds", type=float, default=60)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--index-limit", type=int, default=1000)
    parser.add_argument(
        "--job-types",
        default="ingest,index",
        help="逗号分隔：ingest,index（默认两者都领）",
    )
    parser.add_argument(
        "--data-root",
        default="",
        help="相对 source_path 的根目录；默认读环境变量 KB_DATA_ROOT",
    )
    parser.add_argument(
        "--skip-vector-on-ingest",
        action="store_true",
        help="入库后只做 FTS，不做向量（排查用）",
    )
    parser.add_argument(
        "--no-renew",
        action="store_true",
        help="关闭续租线程（仍使用领取时的租约）",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    types = tuple(part.strip() for part in args.job_types.split(",") if part.strip())
    worker: KbWorker | None = None
    try:
        worker = build_kb_worker(
            owner=args.owner,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            index_limit=args.index_limit,
            renew=not args.no_renew,
            job_types=types or DEFAULT_JOB_TYPES,
            data_root=args.data_root or None,
            skip_vector_on_ingest=args.skip_vector_on_ingest,
        )
    except (ConfigError, KnowledgeError) as exc:
        print(f"失败：{exc}")
        return 1
    assert worker is not None
    print(
        f"kb-worker owner={worker.owner} types={','.join(types or DEFAULT_JOB_TYPES)} "
        f"mode={'once' if args.once else 'loop'}"
    )
    try:
        if args.once:
            done = worker.run_once()
            if done is None:
                print("idle：无待处理任务")
                return 0
            print(
                f"job_id={done.job_id} job_type={done.job_type} status={done.status} "
                f"attempts={done.attempts}/{done.max_attempts} error={done.error}"
            )
            return 0 if done.status in {"succeeded", "pending"} else 1
        try:
            worker.run_forever()
        except KeyboardInterrupt:
            worker.stop()
            print("已停止")
        return 0
    finally:
        worker.close()


if __name__ == "__main__":
    raise SystemExit(main())
