"""知识库异步任务队列：入队、领取、租约与收尾。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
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

# 文档标识只来自 Markdown frontmatter，禁止经任务 payload 传入。
_FRONTMATTER_ONLY_KEYS = frozenset({"doc_key", "version_label"})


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
    frontmatter_keys = sorted(key for key in payload if key in _FRONTMATTER_ONLY_KEYS)
    if frontmatter_keys:
        raise ConfigError(
            "payload 不能包含 "
            + ", ".join(frontmatter_keys)
            + "。请写在 Markdown frontmatter（doc_key/doc_id、version_label/version），"
            "不要经入队参数或 payload 传入。"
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
    """Postgres 任务表：入队/查询/领取/租约。执行逻辑在 worker，不在本类。"""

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

    def claim_next(
        self,
        *,
        owner: str,
        job_type: str | None = "index",
        job_types: Sequence[str] | None = None,
        lease_seconds: float = 60,
    ) -> KbJob | None:
        """领取一条可执行任务（pending，或租约已过期的 running）。SKIP LOCKED 防双领。

        job_types 优先；否则用单个 job_type。传多个类型时按 created_at 全局最早先领。
        """
        owner = (owner or "").strip()
        if not owner:
            raise ConfigError("领取任务必须提供 owner")
        if lease_seconds <= 0:
            raise ConfigError("lease_seconds 必须 > 0")
        types = _normalize_claim_types(job_type=job_type, job_types=job_types)
        lease_until = _utcnow() + timedelta(seconds=lease_seconds)
        with self._db.connection() as conn:
            # 已达 max_attempts 的过期 running：直接 failed，禁止再次执行。
            conn.execute(
                """
                UPDATE kb_job
                   SET status = 'failed',
                       owner = '',
                       lease_expires_at = NULL,
                       finished_at = COALESCE(finished_at, now()),
                       error = CASE
                           WHEN error = '' THEN 'lease expired after max attempts'
                           ELSE error
                       END
                 WHERE job_type = ANY(%s)
                   AND status = 'running'
                   AND lease_expires_at IS NOT NULL
                   AND lease_expires_at < now()
                   AND attempts >= max_attempts
                """,
                (list(types),),
            )
            row = conn.execute(
                """
                WITH candidate AS (
                    SELECT job_id
                      FROM kb_job
                     WHERE job_type = ANY(%s)
                       AND (
                            status = 'pending'
                         OR (
                                status = 'running'
                            AND lease_expires_at IS NOT NULL
                            AND lease_expires_at < now()
                            AND attempts < max_attempts
                            )
                       )
                     ORDER BY created_at ASC, job_id ASC
                     FOR UPDATE SKIP LOCKED
                     LIMIT 1
                )
                UPDATE kb_job AS j
                   SET status = 'running',
                       owner = %s,
                       attempts = j.attempts + 1,
                       lease_expires_at = %s,
                       started_at = COALESCE(j.started_at, now()),
                       finished_at = NULL,
                       error = CASE
                           WHEN j.status = 'pending' THEN ''
                           ELSE j.error
                       END
                  FROM candidate
                 WHERE j.job_id = candidate.job_id
             RETURNING j.*
                """,
                (list(types), owner, lease_until),
            ).fetchone()
            conn.commit()
        return _row_to_job(row) if row else None

    def renew_lease(
        self,
        job_id: UUID,
        *,
        owner: str,
        lease_seconds: float = 60,
    ) -> KbJob | None:
        """仅当前 owner 持有的 running 任务可续租。"""
        owner = (owner or "").strip()
        if not owner:
            raise ConfigError("续租必须提供 owner")
        if lease_seconds <= 0:
            raise ConfigError("lease_seconds 必须 > 0")
        lease_until = _utcnow() + timedelta(seconds=lease_seconds)
        with self._db.connection() as conn:
            row = conn.execute(
                """
                UPDATE kb_job
                   SET lease_expires_at = %s
                 WHERE job_id = %s
                   AND owner = %s
                   AND status = 'running'
             RETURNING *
                """,
                (lease_until, job_id, owner),
            ).fetchone()
            conn.commit()
        return _row_to_job(row) if row else None

    def mark_succeeded(self, job_id: UUID, *, owner: str) -> KbJob | None:
        owner = (owner or "").strip()
        if not owner:
            raise ConfigError("完成任务必须提供 owner")
        with self._db.connection() as conn:
            row = conn.execute(
                """
                UPDATE kb_job
                   SET status = 'succeeded',
                       error = '',
                       owner = '',
                       lease_expires_at = NULL,
                       finished_at = now()
                 WHERE job_id = %s
                   AND owner = %s
                   AND status = 'running'
             RETURNING *
                """,
                (job_id, owner),
            ).fetchone()
            conn.commit()
        return _row_to_job(row) if row else None

    def mark_failed(
        self,
        job_id: UUID,
        *,
        owner: str,
        error: str,
    ) -> KbJob | None:
        """失败：未达 max_attempts 则回 pending 可重试，否则 failed。"""
        owner = (owner or "").strip()
        if not owner:
            raise ConfigError("标记失败必须提供 owner")
        message = (error or "").strip() or "unknown error"
        if len(message) > 2000:
            message = message[:2000]
        with self._db.connection() as conn:
            row = conn.execute(
                """
                UPDATE kb_job
                   SET status = CASE
                           WHEN attempts >= max_attempts THEN 'failed'
                           ELSE 'pending'
                       END,
                       error = %s,
                       owner = '',
                       lease_expires_at = NULL,
                       finished_at = CASE
                           WHEN attempts >= max_attempts THEN now()
                           ELSE NULL
                       END,
                       started_at = CASE
                           WHEN attempts >= max_attempts THEN started_at
                           ELSE NULL
                       END
                 WHERE job_id = %s
                   AND owner = %s
                   AND status = 'running'
             RETURNING *
                """,
                (message, job_id, owner),
            ).fetchone()
            conn.commit()
        return _row_to_job(row) if row else None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _normalize_claim_types(
    *,
    job_type: str | None,
    job_types: Sequence[str] | None,
) -> tuple[str, ...]:
    if job_types is not None:
        raw = [str(item).strip() for item in job_types if str(item).strip()]
    elif job_type is not None:
        raw = [job_type.strip()] if job_type.strip() else []
    else:
        raw = list(KB_JOB_TYPES)
    if not raw:
        raise ConfigError("领取任务必须指定 job_type 或 job_types")
    bad = sorted({item for item in raw if item not in KB_JOB_TYPES})
    if bad:
        raise ConfigError(f"无效任务类型：{', '.join(bad)}")
    # 保序去重
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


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
