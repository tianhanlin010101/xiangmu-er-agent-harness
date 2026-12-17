"""灌入 CI 检索评测用知识库。stdout 只输出 KB UUID。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_ingestor
from agent_app.knowledge.fts_store import PgFtsStore

REFUND = ROOT / "knowledge" / "refund-policy.md"
KB_NAME = "ci-eval"


def main() -> int:
    try:
        settings = load_settings().model_copy(update={"embedding_enabled": False})
        if not settings.postgres_dsn.strip():
            print("失败：未配置 POSTGRES_DSN", file=sys.stderr)
            return 1
        if not REFUND.is_file():
            print(f"失败：找不到 {REFUND}", file=sys.stderr)
            return 1
        ingestor = build_ingestor(settings)
        kb, _rule = ingestor.ensure_knowledge_base(
            tenant_id=settings.api_tenant_id,
            store_id=settings.api_store_id,
            name=KB_NAME,
            description="CI 检索与工具选择基线",
        )
        fts = PgFtsStore(ingestor.db, settings)
        stats = fts.stats(knowledge_base_id=kb.knowledge_base_id)
        if stats.total == 0:
            uploaded = ingestor.ingest_file(
                kb_id=kb.knowledge_base_id,
                file=REFUND,
                uploaded_by="ci",
            )
            if uploaded.status != "inserted" or uploaded.document is None:
                print(f"失败：入库 {uploaded.status} {uploaded.error}", file=sys.stderr)
                return 1
            fts.backfill(document_id=uploaded.document.document_id)
            print(
                f"已入库 {REFUND.name} chunks={len(uploaded.chunks)}",
                file=sys.stderr,
            )
        else:
            pending = fts.backfill(knowledge_base_id=kb.knowledge_base_id)
            print(
                f"复用知识库 chunks={stats.total} backfill={pending}",
                file=sys.stderr,
            )
        print(str(kb.knowledge_base_id))
        return 0
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 2
    except (KnowledgeError, ValueError, RuntimeError, OSError) as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
