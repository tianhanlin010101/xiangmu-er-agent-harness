"""手工验证全文检索。"""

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
from agent_app.knowledge.fts_store import PgFtsStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按关键词检索知识库切片")
    parser.add_argument("--query", required=True)
    parser.add_argument("--kb-id", default="")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--mode", choices=["or", "and"], default="or")
    args = parser.parse_args(argv)
    kb_ids = [UUID(args.kb_id)] if args.kb_id else None
    try:
        settings = load_settings()
        ingestor = build_ingestor(settings)
        store = PgFtsStore(ingestor.db, settings)
        hits = store.search(
            query=args.query,
            knowledge_base_ids=kb_ids,
            limit=args.limit,
            mode=args.mode,
        )
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    if not hits:
        print("无命中。")
        return 0
    for hit in hits:
        preview = hit.content.replace("\n", " ")[:80]
        print(
            f"{hit.rank}. score={hit.score:.4f} heading={hit.heading} "
            f"chunk_id={hit.chunk_id}"
        )
        print(f"   {preview}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
