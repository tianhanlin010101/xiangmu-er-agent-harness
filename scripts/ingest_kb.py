"""上传 Markdown。一次上传一行文档，失败不写文档，不改已有数据。"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import (
    DatabaseUnavailable,
    KnowledgeError,
    WeaviateUnavailable,
)
from agent_app.knowledge.factory import build_indexer, build_ingestor
from agent_app.knowledge.fts_store import PgFtsStore
from agent_app.knowledge.ingestion import format_batch_summary, format_ingest_result


def _date(text: str) -> date | None:
    if not text:
        return None
    return date.fromisoformat(text)


def _index_document(settings, db, indexer, result) -> None:
    if result.status != "inserted" or result.document is None:
        return
    document_id = result.document.document_id
    total = len(result.chunks)
    fts_n = 0
    try:
        fts_n = PgFtsStore(db, settings).backfill(document_id=document_id)
    except Exception as exc:  # noqa: BLE001
        print(f"警告：全文索引失败（{exc}）")
    vec_line = "向量 跳过"
    if indexer is not None:
        try:
            indexed = indexer.index_pending(document_id=document_id)
            vec_line = f"向量 {indexed.ready}/{total} ready"
            if indexed.failed:
                print(f"警告：向量索引失败 {indexed.failed} 条")
        except WeaviateUnavailable as exc:
            print(f"警告：向量未建，稍后跑 index_kb_chunks.py（{exc}）")
            vec_line = "向量未建"
        except Exception as exc:  # noqa: BLE001
            print(f"警告：向量索引失败（{exc}）")
            vec_line = "向量未建"
    elif settings.embedding_enabled:
        vec_line = "向量未建"
    print(f"{vec_line} | 全文 {fts_n} 条")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "同步上传知识库 Markdown（排查/重试用）。"
            "默认异步路径：enqueue_kb_job.py enqueue --type ingest + run_kb_worker.py"
        )
    )
    parser.add_argument("--kb-id", required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="单个 Markdown 文件")
    group.add_argument("--path", help="目录（只扫描一层 *.md）")
    parser.add_argument("--by", required=True, help="上传人")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--no-index", action="store_true", help="上传后不自动建全文/向量索引")
    parser.add_argument("--tenant", default="")
    parser.add_argument("--store", default="")
    parser.add_argument("--effective-from", default="", help="YYYY-MM-DD，优先于 frontmatter")
    parser.add_argument("--effective-to", default="", help="YYYY-MM-DD，空表示长期有效")
    args = parser.parse_args(argv)
    indexer = None
    try:
        kb_id = UUID(args.kb_id)
        settings = load_settings()
        ingestor = build_ingestor(settings)
        results = ingestor.ingest_path(
            kb_id=kb_id,
            path=args.file or args.path,
            uploaded_by=args.by,
            dry_run=args.dry_run,
            tenant_id=args.tenant or None,
            store_id=args.store or None,
            effective_from=_date(args.effective_from),
            effective_to=_date(args.effective_to),
        )
        if not args.dry_run and not args.no_index and settings.embedding_enabled:
            try:
                indexer = build_indexer(settings, db=ingestor.db)
            except WeaviateUnavailable as exc:
                print(f"警告：向量未建，稍后跑 index_kb_chunks.py（{exc}）")
            except Exception as exc:  # noqa: BLE001
                print(f"警告：向量索引失败（{exc}）")
        preview = 3 if args.verbose or args.dry_run else 0
        for result in results:
            print(format_ingest_result(result, preview=preview))
            if args.verbose and result.run_id:
                print(f"run_id={result.run_id}")
            if not args.dry_run and not args.no_index:
                _index_document(settings, ingestor.db, indexer, result)
            print()
        print(format_batch_summary(results))
        if any(item.status == "failed" for item in results):
            return 3
        return 0
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    finally:
        if indexer is not None and indexer.weaviate is not None:
            indexer.weaviate.close()


if __name__ == "__main__":
    raise SystemExit(main())
