"""把 pending 切片写入 Weaviate。可反复跑。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import (
    DatabaseUnavailable,
    EmbeddingError,
    KnowledgeError,
    WeaviateUnavailable,
)
from agent_app.knowledge.factory import build_indexer
from agent_app.knowledge.indexer import format_index_result, format_index_stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为知识库切片建立向量索引")
    parser.add_argument("--kb-id", default="")
    parser.add_argument("--document-id", default="")
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--reindex", action="store_true", help="ready 打回 pending")
    parser.add_argument("--retry-failed", action="store_true", help="failed 打回 pending")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.kb_id and not args.document_id:
        parser.error("请指定 --kb-id 或 --document-id。")
    kb_id = UUID(args.kb_id) if args.kb_id else None
    document_id = UUID(args.document_id) if args.document_id else None
    indexer = None
    try:
        settings = load_settings()
        connect_vector = not args.stats and not args.dry_run
        indexer = build_indexer(settings, connect_vector=connect_vector)
        if args.retry_failed:
            n = indexer.retry_failed(
                knowledge_base_id=kb_id, document_id=document_id
            )
            print(f"已将 {n} 条 failed 打回 pending（超长永久失败除外）。")
        if args.reindex:
            n = indexer.reset(knowledge_base_id=kb_id, document_id=document_id)
            print(f"已将 {n} 条 ready 打回 pending。")
        if args.stats:
            print(format_index_stats(indexer.stats(knowledge_base_id=kb_id)))
            return 0
        result = indexer.index_pending(
            knowledge_base_id=kb_id,
            document_id=document_id,
            limit=args.limit,
            dry_run=args.dry_run,
        )
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except WeaviateUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except EmbeddingError as exc:
        print(f"失败：{exc}")
        return 1
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    finally:
        if indexer is not None and indexer.weaviate is not None:
            indexer.weaviate.close()
    print(format_index_result(result))
    if result.failed:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
