"""知识库异步 worker：阶段 3 只领取并执行 index 任务。不处理 ingest，不改 API。"""

from __future__ import annotations

import logging
import socket
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable
from uuid import UUID

from agent_app.config import Settings, load_settings
from agent_app.knowledge.exceptions import ConfigError, KnowledgeError
from agent_app.knowledge.factory import build_indexer, build_job_store
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.job_store import PgKbJobStore
from agent_app.knowledge.models import KbJob

logger = logging.getLogger(__name__)


def default_owner_id() -> str:
    return f"kb-worker-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


def close_indexer(indexer: ChunkIndexer) -> None:
    """关闭 indexer 持有的 Weaviate、embedding 客户端与其 Database 连接池。"""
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


class KbIndexWorker:
    """单任务串行：一次只 claim 一条 index；可选 1 条续租线程；复用 indexer。"""

    def __init__(
        self,
        store: PgKbJobStore,
        *,
        owner: str,
        lease_seconds: float = 60,
        poll_seconds: float = 1.0,
        index_limit: int = 1000,
        run_index: Callable[[KbJob], Any] | None = None,
        renew: bool = True,
        settings: Settings | None = None,
        indexer: ChunkIndexer | None = None,
    ) -> None:
        self._store = store
        self._owner = (owner or "").strip() or default_owner_id()
        if lease_seconds <= 0:
            raise ConfigError("lease_seconds 必须 > 0")
        if poll_seconds <= 0:
            raise ConfigError("poll_seconds 必须 > 0")
        if index_limit < 1:
            raise ConfigError("index_limit 必须 >= 1")
        self._lease_seconds = lease_seconds
        self._poll_seconds = poll_seconds
        self._index_limit = index_limit
        self._run_index = run_index
        self._renew = renew
        self._settings = settings
        self._indexer = indexer
        # 外部注入的 indexer 不由 worker 关闭，避免误关 job store 的连接池。
        self._owns_indexer = indexer is None and run_index is None
        self._stop = threading.Event()
        self._closed = False

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def indexer(self) -> ChunkIndexer | None:
        return self._indexer

    def stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        """释放 worker 自建的 indexer 资源；不关闭 job store。"""
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        if self._owns_indexer and self._indexer is not None:
            close_indexer(self._indexer)
            self._indexer = None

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
        """领取并处理至多一条 index 任务；无任务返回 None。"""
        if self._closed:
            raise ConfigError("worker 已关闭")
        job = self._store.claim_next(
            owner=self._owner,
            job_type="index",
            lease_seconds=self._lease_seconds,
        )
        if job is None:
            return None
        logger.info(
            "event=kb_job_claimed job_id=%s attempts=%s/%s",
            job.job_id,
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
            if job.job_type != "index":
                raise ConfigError(f"阶段 3 worker 只处理 index，收到：{job.job_type}")
            self._execute_index(job)
            done = self._store.mark_succeeded(job.job_id, owner=self._owner)
            if done is None:
                logger.warning(
                    "event=kb_job_succeed_lost job_id=%s owner=%s",
                    job.job_id,
                    self._owner,
                )
                return self._store.get(job.job_id)
            logger.info("event=kb_job_succeeded job_id=%s", job.job_id)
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

    def _ensure_indexer(self) -> ChunkIndexer:
        if self._indexer is not None:
            return self._indexer
        if not self._owns_indexer:
            raise ConfigError("未配置 indexer")
        self._indexer = build_indexer(self._settings)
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
        indexer = self._ensure_indexer()
        indexer.index_pending(
            knowledge_base_id=kb_id,
            document_id=document_id,
            limit=self._index_limit,
        )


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
    indexer: ChunkIndexer | None = None,
) -> KbIndexWorker:
    resolved = settings if settings is not None else load_settings()
    store = build_job_store(resolved)
    return KbIndexWorker(
        store,
        owner=owner or default_owner_id(),
        lease_seconds=lease_seconds,
        poll_seconds=poll_seconds,
        index_limit=index_limit,
        run_index=run_index,
        renew=renew,
        settings=resolved,
        indexer=indexer,
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="知识库 index worker（阶段 3：只跑向量索引任务）"
    )
    parser.add_argument("--once", action="store_true", help="最多处理一条后退出")
    parser.add_argument("--owner", default="", help="worker 标识；默认自动生成")
    parser.add_argument("--lease-seconds", type=float, default=60)
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--index-limit", type=int, default=1000)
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
    worker: KbIndexWorker | None = None
    try:
        worker = build_index_worker(
            owner=args.owner,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            index_limit=args.index_limit,
            renew=not args.no_renew,
        )
    except (ConfigError, KnowledgeError) as exc:
        print(f"失败：{exc}")
        return 1
    assert worker is not None
    print(f"kb-worker owner={worker.owner} mode={'once' if args.once else 'loop'}")
    try:
        if args.once:
            done = worker.run_once()
            if done is None:
                print("idle：无待处理 index 任务")
                return 0
            print(
                f"job_id={done.job_id} status={done.status} "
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
