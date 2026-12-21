"""从 Settings 构造知识库入库器，管理连接池并执行迁移。"""

from __future__ import annotations

import atexit
import logging
import re
from pathlib import Path
from uuid import UUID

from agent_app.config import Settings, load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, WeaviateUnavailable
from agent_app.knowledge.indexer import ChunkIndexer
from agent_app.knowledge.ingestion import Ingestor

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 3
_DOLLAR_TAG = re.compile(r"\$[A-Za-z0-9_]*\$")


def split_sql(script: str) -> list[str]:
    """按分号拆语句，保留 dollar-quote 块（DO $$ ... $$）。"""
    statements: list[str] = []
    buf: list[str] = []
    i = 0
    n = len(script)
    in_single = False
    dollar: str | None = None
    while i < n:
        if dollar is not None:
            end = script.find(dollar, i)
            if end < 0:
                buf.append(script[i:])
                break
            buf.append(script[i : end + len(dollar)])
            i = end + len(dollar)
            dollar = None
            continue
        ch = script[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and script[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == "$":
            matched = _DOLLAR_TAG.match(script, i)
            if matched:
                dollar = matched.group(0)
                buf.append(dollar)
                i = matched.end()
                continue
        if ch == ";":
            sql = "".join(buf).strip()
            if sql:
                statements.append(sql)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    leftover = "".join(buf).strip()
    if leftover:
        statements.append(leftover)
    return statements


class Database:
    """用途：连接池 + 幂等建表。"""

    def __init__(self, dsn: str) -> None:
        import psycopg
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        try:
            probe = psycopg.connect(
                dsn, row_factory=dict_row, connect_timeout=CONNECT_TIMEOUT
            )
            probe.close()
        except Exception as exc:  # noqa: BLE001
            raise DatabaseUnavailable(
                f"连不上 PostgreSQL（{exc}）。请确认 POSTGRES_DSN 正确，且 Postgres 容器已启动。"
            ) from exc
        self._pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=4,
            timeout=CONNECT_TIMEOUT,
            reconnect_timeout=CONNECT_TIMEOUT,
            kwargs={"connect_timeout": CONNECT_TIMEOUT, "row_factory": dict_row},
            check=ConnectionPool.check_connection,
            open=True,
        )
        self.ensure_schema()

    def connection(self):
        return self._pool.connection()

    def close(self) -> None:
        pool = getattr(self, "_pool", None)
        if pool is not None:
            pool.close()
            self._pool = None  # type: ignore[assignment]

    def ensure_schema(self) -> None:
        folder = Path(__file__).with_name("migrations")
        with self.connection() as conn:
            for path in sorted(folder.glob("*.sql")):
                script = path.read_text(encoding="utf-8")
                for sql in split_sql(script):
                    conn.execute(sql)
            conn.commit()


def build_ingestor(settings: Settings | None = None, *, db=None) -> Ingestor:
    """用途：脚本/worker 入口。可注入已有 Database，避免重复连接池。"""
    resolved = settings if settings is not None else load_settings()
    database = db if db is not None else _database(resolved)
    from agent_app.knowledge.chunk_store import PgChunkStore
    from agent_app.knowledge.document_store import PgDocumentStore
    from agent_app.knowledge.rule_store import PgRuleStore

    return Ingestor(
        db=database,
        rules=PgRuleStore(database),
        documents=PgDocumentStore(database),
        chunks=PgChunkStore(database),
        vector_enabled=resolved.embedding_enabled,
    )


def build_job_store(settings: Settings | None = None):
    """用途：知识库异步任务入队/查询。不执行入库或索引。"""
    from agent_app.knowledge.job_store import PgKbJobStore

    resolved = settings if settings is not None else load_settings()
    return PgKbJobStore(_database(resolved))


def _database(settings: Settings):
    dsn = settings.postgres_dsn.strip()
    if not dsn:
        raise DatabaseUnavailable(
            "未配置 POSTGRES_DSN。请在 .env 填写连接串后再运行知识库脚本。"
        )
    return Database(dsn)


def parse_kb_ids(raw: str) -> list[UUID]:
    """逗号分隔的知识库 id。非法 UUID 立刻失败。"""
    ids: list[UUID] = []
    for part in (raw or "").split(","):
        text = part.strip()
        if not text:
            continue
        try:
            ids.append(UUID(text))
        except ValueError as exc:
            raise ValueError(f"KB_IDS 含有非法 UUID：{text}") from exc
    return ids


def build_retriever(
    settings: Settings | None = None,
    *,
    pool: int = 20,
    k: int = 60,
    w_fts: float | None = None,
    w_vec: float | None = None,
):
    """用途：对话和 search_kb.py 共用。未配置 DSN 时返回 None。"""
    resolved = settings if settings is not None else load_settings()
    if not resolved.postgres_dsn.strip():
        return None
    from agent_app.knowledge.fts_store import PgFtsStore
    from agent_app.knowledge.retrieval import HybridRetriever
    from agent_app.knowledge.weaviate_store import WeaviateStore

    db = _database(resolved)
    fts = PgFtsStore(db, resolved)
    embedder = None
    weaviate = None
    if resolved.embedding_enabled:
        from agent_app.knowledge.embeddings import build_embedder

        embedder = build_embedder(resolved)
        try:
            weaviate = WeaviateStore(
                resolved.weaviate_url,
                resolved.weaviate_grpc_port,
                resolved.weaviate_collection,
            )
            weaviate.ensure_collection()
        except WeaviateUnavailable:
            logger.warning("Weaviate 不可用，检索降级为全文")
            weaviate = None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Weaviate 不可用，检索降级为全文（%s）", exc)
            weaviate = None
    retriever = HybridRetriever(
        db=db,
        fts=fts,
        embedder=embedder,
        weaviate=weaviate,
        pool=pool,
        k=k,
        w_fts=resolved.rrf_fts_weight if w_fts is None else w_fts,
        w_vec=resolved.rrf_vector_weight if w_vec is None else w_vec,
        min_vector_score=resolved.kb_min_vector_score,
    )
    atexit.register(retriever.close)
    return retriever


def open_weaviate(settings: Settings):
    """用途：对账和物理删除。不自动建集合。"""
    from agent_app.knowledge.weaviate_store import WeaviateStore

    return WeaviateStore(
        settings.weaviate_url,
        settings.weaviate_grpc_port,
        settings.weaviate_collection,
    )


def build_indexer(
    settings: Settings | None = None,
    *,
    db=None,
    embedder=None,
    weaviate=None,
    connect_vector: bool = True,
) -> ChunkIndexer:
    """用途：索引脚本入口。connect_vector=False 时只连 PG（--stats / --dry-run）。"""
    resolved = settings if settings is not None else load_settings()
    db = db if db is not None else _database(resolved)
    store = weaviate
    if connect_vector and store is None:
        try:
            store = open_weaviate(resolved)
            store.ensure_collection()
        except WeaviateUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise WeaviateUnavailable(
                f"连不上 Weaviate（{exc}）。请确认 {resolved.weaviate_url} 可访问。"
            ) from exc
    resolved_embedder = embedder
    if connect_vector and resolved_embedder is None:
        from agent_app.knowledge.embeddings import build_embedder

        resolved_embedder = build_embedder(resolved)
    return ChunkIndexer(
        db=db,
        settings=resolved,
        embedder=resolved_embedder,
        weaviate=store,
    )
