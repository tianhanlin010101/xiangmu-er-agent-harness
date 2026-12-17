"""编排解析、切块、校验、事务入库。一次上传一行，不比较旧文档。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from time import perf_counter
from uuid import UUID, uuid4

from agent_app.knowledge.chunker import chunk_document
from agent_app.knowledge.exceptions import (
    ConfigError,
    IngestFailedError,
    KnowledgeBaseDisabled,
    KnowledgeBaseNotFound,
    KnowledgeError,
)
from agent_app.knowledge.models import Chunk, ChunkDraft, ChunkRule, Document, KnowledgeBase
from agent_app.knowledge.parser import parse_file
from agent_app.knowledge.rule_store import default_rule
from agent_app.knowledge.validation import validate_effective_range, validate_rule


@dataclass
class IngestResult:
    status: str  # inserted / dry-run / failed
    knowledge_base: KnowledgeBase
    rule: ChunkRule
    document: Document | None
    chunks: list[Chunk] | list[ChunkDraft]
    elapsed_ms: int
    run_id: UUID | None = None
    error: str = ""
    source_uri: str = ""


class Ingestor:
    def __init__(self, db, rules, documents, chunks, vector_enabled: bool = False) -> None:
        self.db = db
        self.rules = rules
        self.documents = documents
        self.chunks = chunks
        self.vector_enabled = vector_enabled

    def ensure_knowledge_base(
        self,
        *,
        tenant_id: str,
        store_id: str,
        name: str,
        description: str = "",
        mode: str = "default",
        updated_by: str = "",
        chunk_size: int | None = None,
        min_chunk_size: int | None = None,
        max_chunk_size: int | None = None,
        overlap: int | None = None,
        max_overlap_ratio: float | None = None,
        table_policy: str | None = None,
        code_block_policy: str | None = None,
        keep_separator: bool | None = None,
        trim_whitespace: bool | None = None,
        heading_levels: list[int] | None = None,
        separators: list[str] | None = None,
    ) -> tuple[KnowledgeBase, ChunkRule]:
        if mode not in {"default", "custom"}:
            raise ConfigError("规则模式只能是 default 或 custom。")
        extras: dict = {}
        if chunk_size is not None:
            extras["chunk_size"] = chunk_size
        if min_chunk_size is not None:
            extras["min_chunk_size"] = min_chunk_size
        if max_chunk_size is not None:
            extras["max_chunk_size"] = max_chunk_size
        if overlap is not None:
            extras["chunk_overlap"] = overlap
        if max_overlap_ratio is not None:
            extras["max_overlap_ratio"] = max_overlap_ratio
        if table_policy is not None:
            extras["table_policy"] = table_policy
        if code_block_policy is not None:
            extras["code_block_policy"] = code_block_policy
        if keep_separator is not None:
            extras["keep_separator"] = keep_separator
        if trim_whitespace is not None:
            extras["trim_whitespace"] = trim_whitespace
        if heading_levels is not None:
            extras["heading_levels"] = heading_levels
        if separators is not None:
            extras["separators"] = separators
        if mode == "default" and extras:
            raise ConfigError(
                "默认模式不能传自定义规则。请用 --rule-mode custom，或创建后运行 update_kb_rule。"
            )
        existing = self._get_kb_by_name(tenant_id, store_id, name)
        if existing is not None:
            try:
                rule = self.rules.current(existing.knowledge_base_id)
            except KnowledgeError:
                rule = self.rules.insert(default_rule(existing.knowledge_base_id))
                return existing, rule
            if extras or mode == "custom":
                raise ConfigError("知识库已存在，请用 update_kb_rule 修改规则。")
            return existing, rule

        kb_id = uuid4()
        rule = default_rule(
            kb_id,
            mode=mode,
            updated_by=(updated_by or "").strip(),
            **extras,
        )
        validate_rule(rule)
        with self.db.connection() as conn:
            row = conn.execute(
                """
                INSERT INTO kb_knowledge_base (
                    knowledge_base_id, tenant_id, store_id, name, description
                ) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, store_id, name) DO NOTHING
                RETURNING *
                """,
                (kb_id, tenant_id, store_id, name, description),
            ).fetchone()
            if row is None:
                conn.rollback()
                kb = self._get_kb_by_name(tenant_id, store_id, name)
                if kb is None:
                    raise KnowledgeBaseNotFound("创建知识库失败。请检查数据库日志。")
                if extras or mode == "custom":
                    raise ConfigError("知识库已存在，请用 update_kb_rule 修改规则。")
                return kb, self.rules.current(kb.knowledge_base_id)
            kb = _row_to_kb(row)
            saved = self.rules.insert(rule, conn=conn)
            conn.commit()
        return kb, saved

    def ingest_path(
        self,
        *,
        kb_id: UUID,
        path: str | Path,
        uploaded_by: str,
        dry_run: bool = False,
        tenant_id: str | None = None,
        store_id: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> list[IngestResult]:
        if not (uploaded_by or "").strip():
            raise ConfigError("上传人不能为空。请传 --by。")
        if effective_from or effective_to:
            try:
                validate_effective_range(
                    effective_from, effective_to, source="命令行有效期"
                )
            except IngestFailedError as exc:
                raise ConfigError(str(exc)) from exc
        target = Path(path)
        if target.is_file():
            return [
                self.ingest_file(
                    kb_id=kb_id,
                    file=target,
                    uploaded_by=uploaded_by.strip(),
                    dry_run=dry_run,
                    tenant_id=tenant_id,
                    store_id=store_id,
                    effective_from=effective_from,
                    effective_to=effective_to,
                )
            ]
        files = sorted(target.glob("*.md"))
        if not files:
            raise ConfigError(
                f"目录 {target} 下没有 .md 文件。请把 Markdown 文档放在该目录一层，不要依赖子目录。"
            )
        return [
            self.ingest_file(
                kb_id=kb_id,
                file=item,
                uploaded_by=uploaded_by.strip(),
                dry_run=dry_run,
                tenant_id=tenant_id,
                store_id=store_id,
                effective_from=effective_from,
                effective_to=effective_to,
            )
            for item in files
        ]

    def ingest_file(
        self,
        *,
        kb_id: UUID,
        file: str | Path,
        uploaded_by: str,
        dry_run: bool = False,
        tenant_id: str | None = None,
        store_id: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> IngestResult:
        started = perf_counter()
        source_uri = str(file)
        if not (uploaded_by or "").strip():
            raise ConfigError("上传人不能为空。请传 --by。")
        kb, rule = self._load_kb_and_rule(
            kb_id, tenant_id=tenant_id, store_id=store_id
        )
        run_id = None
        if not dry_run:
            run_id = self._start_run(
                knowledge_base_id=kb.knowledge_base_id,
                rule_id=rule.rule_id,
                source_uri=source_uri,
                uploaded_by=uploaded_by.strip(),
            )
        try:
            parsed = parse_file(file, heading_levels=rule.heading_levels)
            doc_key = parsed.doc_id or ""
            version_label = parsed.version or ""
            if run_id:
                self._touch_run_labels(run_id, doc_key, version_label)
            from_date = effective_from if effective_from is not None else parsed.effective_from
            to_date = effective_to if effective_to is not None else parsed.effective_to
            validate_effective_range(from_date, to_date, source=source_uri)
            drafts = chunk_document(parsed, rule)
            elapsed = int((perf_counter() - started) * 1000)
            if dry_run:
                fake_doc = Document(
                    document_id=uuid4(),
                    knowledge_base_id=kb.knowledge_base_id,
                    tenant_id=kb.tenant_id,
                    store_id=kb.store_id,
                    title=parsed.title,
                    source_uri=parsed.source_uri,
                    uploaded_by=uploaded_by.strip(),
                    content_hash=parsed.content_hash,
                    doc_key=doc_key,
                    version_label=version_label,
                    effective_from=from_date,
                    effective_to=to_date,
                    metadata=_meta_from_front(parsed.frontmatter),
                )
                return IngestResult(
                    status="dry-run",
                    knowledge_base=kb,
                    rule=rule,
                    document=fake_doc,
                    chunks=drafts,
                    elapsed_ms=elapsed,
                    source_uri=source_uri,
                )

            document = Document(
                document_id=uuid4(),
                knowledge_base_id=kb.knowledge_base_id,
                tenant_id=kb.tenant_id,
                store_id=kb.store_id,
                title=parsed.title,
                source_uri=source_uri,
                uploaded_by=uploaded_by.strip(),
                content_hash=parsed.content_hash,
                doc_key=doc_key,
                version_label=version_label,
                effective_from=from_date,
                effective_to=to_date,
                metadata=_meta_from_front(parsed.frontmatter),
            )
            with self.db.connection() as conn:
                saved_doc = self.documents.insert(conn, document)
                saved = self.chunks.insert(
                    conn,
                    knowledge_base_id=kb.knowledge_base_id,
                    document_id=saved_doc.document_id,
                    rule=rule,
                    tenant_id=kb.tenant_id,
                    store_id=kb.store_id,
                    drafts=drafts,
                    vector_status="pending" if self.vector_enabled else "skipped",
                )
                conn.commit()
            if run_id is None:
                raise RuntimeError("入库缺少 run_id")
            self._finish_run(run_id, "succeeded", saved_doc.document_id, len(saved), "")
            return IngestResult(
                status="inserted",
                knowledge_base=kb,
                rule=rule,
                document=saved_doc,
                chunks=saved,
                elapsed_ms=int((perf_counter() - started) * 1000),
                run_id=run_id,
                source_uri=source_uri,
            )
        except IngestFailedError as exc:
            message = str(exc)
            if source_uri not in message:
                message = f"文档 {source_uri}：{message}"
            if run_id:
                self._finish_run(run_id, "failed", None, 0, message)
            return IngestResult(
                status="failed",
                knowledge_base=kb,
                rule=rule,
                document=None,
                chunks=[],
                elapsed_ms=int((perf_counter() - started) * 1000),
                run_id=run_id,
                error=message,
                source_uri=source_uri,
            )
        except Exception as exc:
            if run_id:
                self._finish_run(run_id, "failed", None, 0, str(exc))
            raise

    def _load_kb_and_rule(
        self,
        kb_id: UUID,
        *,
        tenant_id: str | None,
        store_id: str | None,
    ) -> tuple[KnowledgeBase, ChunkRule]:
        kb = self._get_kb(kb_id)
        if kb.status != "active":
            raise KnowledgeBaseDisabled(
                f"知识库 {kb.name} 已停用。请改用 status=active 的知识库。"
            )
        if tenant_id and tenant_id != kb.tenant_id:
            raise ConfigError(
                f"参数 tenant={tenant_id} 与知识库 tenant={kb.tenant_id} 不一致。"
                "请去掉 --tenant 或改成知识库上的租户。"
            )
        if store_id and store_id != kb.store_id:
            raise ConfigError(
                f"参数 store={store_id} 与知识库 store={kb.store_id} 不一致。"
                "请去掉 --store 或改成知识库上的店铺。"
            )
        rule = self.rules.current(kb.knowledge_base_id)
        validate_rule(rule)
        return kb, rule

    def _get_kb(self, kb_id: UUID) -> KnowledgeBase:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM kb_knowledge_base WHERE knowledge_base_id = %s",
                (kb_id,),
            ).fetchone()
        if not row:
            raise KnowledgeBaseNotFound(
                f"找不到知识库 {kb_id}。请先运行 scripts/init_kb.py。"
            )
        return _row_to_kb(row)

    def _get_kb_by_name(self, tenant_id: str, store_id: str, name: str) -> KnowledgeBase | None:
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM kb_knowledge_base
                WHERE tenant_id = %s AND store_id = %s AND name = %s
                """,
                (tenant_id, store_id, name),
            ).fetchone()
        return _row_to_kb(row) if row else None

    def _start_run(
        self,
        *,
        knowledge_base_id: UUID,
        rule_id: UUID,
        source_uri: str,
        uploaded_by: str,
    ) -> UUID:
        run_id = uuid4()
        with self.db.connection() as conn:
            conn.execute(
                """
                INSERT INTO kb_ingest_run (
                    run_id, knowledge_base_id, rule_id, source_uri, uploaded_by, status
                ) VALUES (%s, %s, %s, %s, %s, 'running')
                """,
                (run_id, knowledge_base_id, rule_id, source_uri, uploaded_by),
            )
            conn.commit()
        return run_id

    def _touch_run_labels(self, run_id: UUID, doc_key: str, version_label: str) -> None:
        with self.db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_ingest_run
                SET doc_key = %s, version_label = %s
                WHERE run_id = %s
                """,
                (doc_key, version_label, run_id),
            )
            conn.commit()

    def _finish_run(
        self,
        run_id: UUID,
        status: str,
        document_id: UUID | None,
        chunk_count: int,
        error: str,
    ) -> None:
        with self.db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_ingest_run
                SET status = %s, document_id = %s, chunk_count = %s, error = %s,
                    finished_at = now()
                WHERE run_id = %s
                """,
                (status, document_id, chunk_count, error, run_id),
            )
            conn.commit()


def format_ingest_result(result: IngestResult, *, preview: int = 3) -> str:
    kb = result.knowledge_base
    rule = result.rule
    doc = result.document
    chunks = result.chunks
    sizes = [len(getattr(item, "content", "")) for item in chunks]
    special_table = sum(1 for item in chunks if (getattr(item, "metadata", {}) or {}).get("table"))
    special_short = sum(1 for item in chunks if (getattr(item, "metadata", {}) or {}).get("short"))
    avg = int(sum(sizes) / len(sizes)) if sizes else 0
    lines = [
        f"知识库：{kb.knowledge_base_id} / {kb.name}",
        (
            f"规则：{rule.rule_id} / 目标 {rule.chunk_size} / "
            f"最小 {rule.min_chunk_size} / 最大 {rule.max_chunk_size} / 重叠 {rule.chunk_overlap}"
        ),
        (
            f"文档：{result.source_uri} / "
            f"{doc.doc_key if doc else ''} / {doc.version_label if doc else ''}"
        ),
        f"结果：{result.status}",
        f"切片：{len(chunks)} / 最小 {min(sizes) if sizes else 0} / 平均 {avg} / 最大 {max(sizes) if sizes else 0}",
        f"特殊块：表格 {special_table} / 短块 {special_short}",
        f"耗时：{result.elapsed_ms} ms",
    ]
    if result.error:
        lines.append(f"原因：{result.error}")
        lines.append("已有文档：未改动")
    for item in chunks[:preview]:
        heading = getattr(item, "heading", "") or "(preamble)"
        body = getattr(item, "content", "").replace("\n", " ")
        lines.append(f"  - {heading}：{body[:80]}")
    return "\n".join(lines)


def format_batch_summary(results: list[IngestResult]) -> str:
    counts: dict[str, int] = {}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    parts = " / ".join(
        f"{name} {counts.get(name, 0)}"
        for name in ("inserted", "dry-run", "failed")
        if counts.get(name)
    )
    lines = [f"共 {len(results)} 篇：{parts or '无'}"]
    failures = [item for item in results if item.status == "failed"]
    if failures:
        lines.append("失败：")
        for item in failures:
            lines.append(f"  - {item.error}")
        lines.append("已有文档未改动。请改文件或规则后重新上传。")
    return "\n".join(lines)


def _meta_from_front(front: dict) -> dict:
    skip = {"title", "doc_id", "doc_key", "version", "version_label"}
    out = {}
    for key, value in front.items():
        if key in skip:
            continue
        if hasattr(value, "isoformat"):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


def _row_to_kb(row) -> KnowledgeBase:
    return KnowledgeBase(
        knowledge_base_id=row["knowledge_base_id"],
        tenant_id=row["tenant_id"],
        store_id=row["store_id"],
        name=row["name"],
        description=row["description"],
        status=row["status"],
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )
