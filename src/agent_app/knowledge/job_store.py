"""知识库异步任务队列：入队与查询。本模块不执行入库/索引。"""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from agent_app.knowledge.exceptions import ConfigError
from agent_app.knowledge.models import KB_JOB_STATUSES, KB_JOB_TYPES, KbJob

_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "content",
        "text",
        "body",
        "markdown",
        "file_bytes",
        "raw",
        "data",
    }
)


def validate_job_payload(job_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    """用途：校验任务输入。禁止把大文本/文件正文写进 payload。"""
    if job_type not in KB_JOB_TYPES:
        raise ConfigError(f"不支持的任务类型：{job_type}。可选：{', '.join(KB_JOB_TYPES)}")
    if not isinstance(payload, dict):
        raise ConfigError("payload 必须是对象")
    bad = sorted(key for key in payload if key in _FORBIDDEN_PAYLOAD_KEYS)
    if bad:
        raise ConfigError(
            "payload 不能包含文件正文或大文本字段："
            + ", ".join(bad)
            + "。请只传路径或 document_id 等标识。"
        )
    cleaned = {str(k): v for k, v in payload.items()}
    if job_type == "ingest":
        path = str(cleaned.get("source_path") or "").strip()
        if not path:
            raise ConfigError("ingest 任务必须提供 source_path（本地/共享路径，不含文件内容）")
        cleaned["source_path"] = path
        uploaded_by = str(cleaned.get("uploaded_by") or "").strip()
        if not uploaded_by:
            raise ConfigError("ingest 任务必须提供 uploaded_by")
        cleaned["uploaded_by"] = uploaded_by
    elif job_type == "index":
        doc = str(cleaned.get("document_id") or "").strip()
        kb = str(cleaned.get("knowledge_base_id") or "").strip()
        # knowledge_base_id 也可在行级字段；此处允许 payload 只带 document_id
        if not doc and not kb:
            raise ConfigError("index 任务必须提供 document_id，或在入队时指定 knowledge_base_id")
        if doc:
            cleaned["document_id"] = doc
    return cleaned


class PgKbJobStore:
    """Postgres 任务表读写。阶段 2 只入队/查询，不领取执行。"""

    def __init__(self, db) -> None:
        self._db = db

    def enqueue(
        self,
        *,
        job_type: str,
        payload: dict[str, Any],
        knowledge_base_id: UUID | None = None,
        created_by: str = "",
        max_attempts: int = 3,
        job_id: UUID | None = None,
    ) -> KbJob:
        if max_attempts < 1:
            raise ConfigError("max_attempts 必须 >= 1")
        if job_type == "ingest" and knowledge_base_id is None:
            raise ConfigError("ingest 任务必须提供有效的 knowledge_base_id")
        incoming = dict(payload)
        if knowledge_base_id is not None and "knowledge_base_id" not in incoming:
            incoming["knowledge_base_id"] = str(knowledge_base_id)
        cleaned = validate_job_payload(job_type, incoming)
        if job_type == "index" and knowledge_base_id is None and not cleaned.get("document_id"):
            raise ConfigError("index 任务缺少 knowledge_base_id 与 document_id")
        job = KbJob(
            job_id=job_id or uuid4(),
            job_type=job_type,
            knowledge_base_id=knowledge_base_id,
            payload=cleaned,
            status="pending",
            attempts=0,
            max_attempts=max_attempts,
            created_by=(created_by or "").strip(),
        )
        with self._db.connection() as conn:
            if knowledge_base_id is not None:
                exists = conn.execute(
                    """
                    SELECT 1 AS ok FROM kb_knowledge_base
                    WHERE knowledge_base_id = %s
                    """,
                    (knowledge_base_id,),
                ).fetchone()
                if exists is None:
                    raise ConfigError(
                        f"knowledge_base_id 无效或不存在：{knowledge_base_id}"
                    )
            row = conn.execute(
                """
                INSERT INTO kb_job (
                    job_id, job_type, knowledge_base_id, payload, status,
                    attempts, max_attempts, created_by
                ) VALUES (
                    %s, %s, %s, %s, 'pending', 0, %s, %s
                )
                RETURNING *
                """,
                (
                    job.job_id,
                    job.job_type,
                    job.knowledge_base_id,
                    Jsonb(job.payload),
                    job.max_attempts,
                    job.created_by,
                ),
            ).fetchone()
            conn.commit()
        return _row_to_job(row)

    def get(self, job_id: UUID) -> KbJob | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM kb_job WHERE job_id = %s",
                (job_id,),
            ).fetchone()
        return _row_to_job(row) if row else None

    def list(
        self,
        *,
        knowledge_base_id: UUID | None = None,
        status: str | None = None,
        job_type: str | None = None,
        limit: int = 50,
    ) -> list[KbJob]:
        if status is not None and status not in KB_JOB_STATUSES:
            raise ConfigError(f"无效状态：{status}")
        if job_type is not None and job_type not in KB_JOB_TYPES:
            raise ConfigError(f"无效任务类型：{job_type}")
        if limit < 1 or limit > 500:
            raise ConfigError("limit 必须在 1～500")
        clauses: list[str] = []
        params: list = []
        if knowledge_base_id is not None:
            clauses.append("knowledge_base_id = %s")
            params.append(knowledge_base_id)
        if status is not None:
            clauses.append("status = %s")
            params.append(status)
        if job_type is not None:
            clauses.append("job_type = %s")
            params.append(job_type)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM kb_job
                {where}
                ORDER BY created_at DESC, job_id DESC
                LIMIT %s
                """,
                params,
            ).fetchall()
        return [_row_to_job(row) for row in rows]


def _row_to_job(row) -> KbJob:
    payload = row["payload"]
    if not isinstance(payload, dict):
        payload = dict(payload or {})
    return KbJob(
        job_id=row["job_id"],
        job_type=row["job_type"],
        knowledge_base_id=row["knowledge_base_id"],
        payload=payload,
        status=row["status"],
        attempts=int(row["attempts"]),
        max_attempts=int(row["max_attempts"]),
        owner=row["owner"] or "",
        lease_expires_at=row["lease_expires_at"],
        error=row["error"] or "",
        created_by=row["created_by"] or "",
        created_at=row["created_at"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
    )
