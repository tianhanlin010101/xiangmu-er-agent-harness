"""列出知识库文档：上传时间、上传人、有效期、生命周期、切片数。"""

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
    parser = argparse.ArgumentParser(description="列出知识库文档")
    parser.add_argument("--kb-id", required=True)
    parser.add_argument("--status", default="", help="只看 active / disabled / deleted")
    args = parser.parse_args(argv)
    try:
        kb_id = UUID(args.kb_id)
        ingestor = build_ingestor(load_settings())
        docs = ingestor.documents.list_for_kb(
            kb_id, lifecycle_status=args.status or None
        )
        if not docs:
            print("没有文档。")
            return 0
        for doc in docs:
            chunks = ingestor.chunks.list_for_document(doc.document_id)
            run = ingestor.documents.latest_run(kb_id, doc.document_id)
            start = doc.effective_from.isoformat() if doc.effective_from else "-"
            end = doc.effective_to.isoformat() if doc.effective_to else "长期"
            print(
                f"{doc.document_id}  {doc.title}  {doc.source_uri}  "
                f"key={doc.doc_key or '-'}  v={doc.version_label or '-'}  "
                f"{doc.lifecycle_status}  {doc.uploaded_at}  by={doc.uploaded_by}  "
                f"{start}~{end}  chunks={len(chunks)}  last_run={run['status'] if run else '-'}"
            )
            if doc.lifecycle_status == "disabled" and doc.disabled_reason:
                print(f"  停用：{doc.disabled_reason}  by={doc.disabled_by}")
            if doc.lifecycle_status == "deleted" and doc.deleted_reason:
                print(f"  删除：{doc.deleted_reason}  by={doc.deleted_by}")
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
