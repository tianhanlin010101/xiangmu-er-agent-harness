"""人工设置文档生命周期：active / disabled / deleted。不删切片。"""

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="设置文档生命周期")
    parser.add_argument("--document-id", required=True)
    parser.add_argument(
        "--status",
        required=True,
        choices=["active", "disabled", "deleted"],
    )
    parser.add_argument("--by", required=True)
    parser.add_argument("--reason", default="")
    args = parser.parse_args(argv)
    try:
        ingestor = build_ingestor(load_settings())
        doc = ingestor.documents.set_lifecycle(
            document_id=UUID(args.document_id),
            status=args.status,
            updated_by=args.by,
            reason=args.reason,
        )
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    print(f"document_id={doc.document_id}  lifecycle_status={doc.lifecycle_status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
