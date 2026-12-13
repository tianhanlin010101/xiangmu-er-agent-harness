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
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.ingestion import format_batch_summary, format_ingest_result


def _date(text: str) -> date | None:
    if not text:
        return None
    return date.fromisoformat(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="上传知识库 Markdown")
    parser.add_argument("--kb-id", required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--file", help="单个 Markdown 文件")
    group.add_argument("--path", help="目录（只扫描一层 *.md）")
    parser.add_argument("--by", required=True, help="上传人")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--tenant", default="")
    parser.add_argument("--store", default="")
    parser.add_argument("--effective-from", default="", help="YYYY-MM-DD，优先于 frontmatter")
    parser.add_argument("--effective-to", default="", help="YYYY-MM-DD，空表示长期有效")
    args = parser.parse_args(argv)
    try:
        kb_id = UUID(args.kb_id)
        ingestor = build_ingestor(load_settings())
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
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    preview = 3 if args.verbose or args.dry_run else 0
    for result in results:
        print(format_ingest_result(result, preview=preview))
        if args.verbose and result.run_id:
            print(f"run_id={result.run_id}")
        print()
    print(format_batch_summary(results))
    if any(item.status == "failed" for item in results):
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
