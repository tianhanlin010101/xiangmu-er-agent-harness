"""给 kb_chunk 回填 jieba 分词，写入 content_tokens。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.fts_store import PgFtsStore, format_fts_stats
from agent_app.knowledge.tokenizer import tokenizer_version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回填知识库全文索引")
    parser.add_argument("--kb-id", default="")
    parser.add_argument("--document-id", default="")
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--stats", action="store_true")
    parser.add_argument("--reindex", action="store_true", help="tokenizer_version 置空后重算")
    args = parser.parse_args(argv)
    kb_id = UUID(args.kb_id) if args.kb_id else None
    document_id = UUID(args.document_id) if args.document_id else None
    try:
        settings = load_settings()
        ingestor = build_ingestor(settings)
        store = PgFtsStore(ingestor.db, settings)
        if args.reindex:
            n = store.reset_versions(
                knowledge_base_id=kb_id, document_id=document_id
            )
            print(f"已将 {n} 条 tokenizer_version 置空。版本={tokenizer_version(settings)}")
        if args.stats:
            print(format_fts_stats(store.stats(knowledge_base_id=kb_id, document_id=document_id)))
            return 0
        done = store.backfill(
            knowledge_base_id=kb_id,
            document_id=document_id,
            limit=args.limit,
        )
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    print(f"已回填 {done} 条。版本={tokenizer_version(settings)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
