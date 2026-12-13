"""物理删除一篇文档及其切片。必须显式 --yes。"""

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
    KnowledgeError,
    WeaviateUnavailable,
)
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.weaviate_store import WeaviateStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="物理删除文档和切片")
    parser.add_argument("--document-id", required=True)
    parser.add_argument("--by", required=True)
    parser.add_argument("--yes", action="store_true", help="确认删除")
    args = parser.parse_args(argv)
    if not args.yes:
        print("未删除。确认时请加上 --yes。")
        return 1
    store = None
    try:
        settings = load_settings()
        document_id = UUID(args.document_id)
        store = WeaviateStore(
            settings.weaviate_url,
            settings.weaviate_grpc_port,
            settings.weaviate_collection,
        )
        store.delete_document(str(document_id))
        ingestor = build_ingestor(settings)
        ingestor.documents.purge(document_id)
    except WeaviateUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    finally:
        if store is not None:
            store.close()
    print(f"已物理删除 document_id={args.document_id}  by={args.by}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
