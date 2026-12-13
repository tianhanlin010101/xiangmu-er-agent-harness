"""人工设置文档有效期。不改生命周期。"""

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


def _date(text: str) -> date | None:
    if not text:
        return None
    return date.fromisoformat(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="设置文档有效期")
    parser.add_argument("--document-id", required=True)
    parser.add_argument("--by", required=True, help="操作人")
    parser.add_argument("--effective-from", default="", help="YYYY-MM-DD，空则清除")
    parser.add_argument("--effective-to", default="", help="YYYY-MM-DD，空表示长期有效")
    parser.add_argument("--clear", action="store_true", help="两个日期都清空")
    args = parser.parse_args(argv)
    try:
        start = None if args.clear else _date(args.effective_from)
        end = None if args.clear else _date(args.effective_to)
        ingestor = build_ingestor(load_settings())
        doc = ingestor.documents.set_validity(
            document_id=UUID(args.document_id),
            effective_from=start,
            effective_to=end,
        )
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    start_text = doc.effective_from.isoformat() if doc.effective_from else "-"
    end_text = doc.effective_to.isoformat() if doc.effective_to else "长期"
    print(
        f"document_id={doc.document_id}  有效期 {start_text} ~ {end_text}  by={args.by}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
