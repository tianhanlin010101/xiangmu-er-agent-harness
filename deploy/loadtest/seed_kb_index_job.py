"""在 loadtest 栈内：灌一篇文档并入队 index 任务，供联合压测时 kb-worker 领取。

用法（在 deploy 目录）：
  docker compose -f compose.loadtest.yml --env-file loadtest/.env.loadtest \\
    exec kb-worker python /app/seed_kb_index_job.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

from agent_app.config import load_settings
from agent_app.knowledge.factory import build_ingestor, build_job_store


def main() -> int:
    settings = load_settings().model_copy(update={"embedding_enabled": False})
    # 入库时先不写向量（由 worker 的 index 任务完成），避免与 worker 抢同一批切片。
    root = Path(os.environ.get("KB_DATA_ROOT", "/data/knowledge"))
    sample = root / "refund-policy.md"
    if not sample.is_file():
        print(f"失败：找不到样例文件 {sample}", file=sys.stderr)
        return 1
    ingestor = build_ingestor(settings)
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="loadtest",
        store_id="store-1",
        name=f"loadtest-kb-{uuid4().hex[:8]}",
    )
    result = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id,
        file=sample,
        uploaded_by="loadtest",
    )
    if result.status != "inserted" or result.document is None:
        print(f"失败：入库状态={result.status} error={result.error}", file=sys.stderr)
        return 1
    # 强制 pending，确保 index 任务有活干
    with ingestor.db.connection() as conn:
        conn.execute(
            """
            UPDATE kb_chunk
               SET vector_status = 'pending'
             WHERE document_id = %s
            """,
            (result.document.document_id,),
        )
        conn.commit()
    store = build_job_store(settings)
    job = store.enqueue(
        job_type="index",
        knowledge_base_id=kb.knowledge_base_id,
        payload={"document_id": str(result.document.document_id)},
        created_by="loadtest",
        max_attempts=3,
    )
    print(f"kb_id={kb.knowledge_base_id}")
    print(f"document_id={result.document.document_id}")
    print(f"chunks={len(result.chunks)}")
    print(f"job_id={job.job_id}")
    print(f"job_status={job.status}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
