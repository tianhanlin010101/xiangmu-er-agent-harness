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
from agent_app.knowledge.factory import build_indexer, open_weaviate
from agent_app.knowledge.indexer import format_index_result, format_index_stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为知识库切片建立向量索引")
    parser.add_argument("--kb-id", default="")
    parser.add_argument("--document-id", default="")
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--stats", action="store_true")
    parser.add_argument(
        "--reindex",
        action="store_true",
        help="仅把 ready 重置为 pending，不重建；重建请再跑一次本脚本",
    )
    parser.add_argument("--retry-failed", action="store_true", help="failed 打回 pending")
    parser.add_argument("--adopt-skipped", action="store_true", help="skipped 打回 pending")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not args.kb_id and not args.document_id:
        parser.error("请指定 --kb-id 或 --document-id。")
    if args.dry_run and (args.stats or args.reindex or args.retry_failed):
        parser.error(
            "--dry-run 不能和 --stats / --reindex / --retry-failed 同时使用。"
        )
    kb_id = UUID(args.kb_id) if args.kb_id else None
    document_id = UUID(args.document_id) if args.document_id else None
    indexer = None
    try:
        settings = load_settings()
        if args.adopt_skipped and not settings.embedding_enabled:
            print(
                "失败：EMBEDDING_ENABLED=false，纳入后也无法索引。"
                "请先配置 EMBEDDING_* 再试。"
            )
            return 1
        connect_vector = not (
            args.stats
            or args.dry_run
            or args.reindex
            or args.retry_failed
            or args.adopt_skipped
        )
        indexer = build_indexer(settings, connect_vector=connect_vector)
        if args.adopt_skipped:
            n = indexer.adopt_skipped(
                knowledge_base_id=kb_id,
                document_id=document_id,
                dry_run=args.dry_run,
            )
            label = "将纳入" if args.dry_run else "已将"
            print(f"{label} {n} 条 skipped。")
        if args.retry_failed:
            n = indexer.retry_failed(
                knowledge_base_id=kb_id, document_id=document_id
            )
            print(f"已将 {n} 条 failed 打回 pending（超长永久失败除外）。")
        if args.reindex:
            n = indexer.reset(knowledge_base_id=kb_id, document_id=document_id)
            print(
                f"已将 {n} 条 ready 重置为 pending。"
                "下一步：再跑一次 index_kb_chunks.py 建立索引。"
            )
        if args.stats:
            print(format_index_stats(indexer.stats(knowledge_base_id=kb_id)))
            store = None
            try:
                store = open_weaviate(settings)
                wv = store.count(str(kb_id) if kb_id else None)
                print(f"Weaviate 对象数：{wv}")
            except Exception as exc:  # noqa: BLE001
                print(f"Weaviate 对账失败，跳过（{exc}）")
            finally:
                if store is not None:
                    store.close()
            return 0
        if args.reindex or args.retry_failed or args.adopt_skipped:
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
