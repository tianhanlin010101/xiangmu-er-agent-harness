"""按 document_id 存文档。不做版本比较、不自动废弃。"""

from __future__ import annotations

from datetime import date
from uuid import UUID

from psycopg.types.json import Jsonb

from agent_app.knowledge.exceptions import ConfigError
from agent_app.knowledge.models import Document
from agent_app.knowledge.validation import validate_effective_range


class PgDocumentStore:
    def __init__(self, db) -> None:
        self._db = db

    def get(self, document_id: UUID) -> Document | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM kb_document WHERE document_id = %s",
                (document_id,),
            ).fetchone()
        return _row_to_document(row) if row else None

    def list_for_kb(
        self,
        knowledge_base_id: UUID,
        *,
        lifecycle_status: str | None = None,
    ) -> list[Document]:
        sql = "SELECT * FROM kb_document WHERE knowledge_base_id = %s"
        params: list = [knowledge_base_id]
        if lifecycle_status:
            sql += " AND lifecycle_status = %s"
            params.append(lifecycle_status)
        sql += " ORDER BY uploaded_at, title"
        with self._db.connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_document(row) for row in rows]

    def insert(self, conn, document: Document) -> Document:
        row = conn.execute(
            """
            INSERT INTO kb_document (
                document_id, knowledge_base_id, tenant_id, store_id, title, source_uri,
                doc_key, version_label, uploaded_by, effective_from, effective_to,
                content_hash, lifecycle_status, metadata
            ) VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s
            )
            RETURNING *
            """,
            (
                document.document_id,
                document.knowledge_base_id,
                document.tenant_id,
                document.store_id,
                document.title,
                document.source_uri,
                document.doc_key,
                document.version_label,
                document.uploaded_by,
                document.effective_from,
                document.effective_to,
                document.content_hash,
                document.lifecycle_status,
                Jsonb(document.metadata),
            ),
        ).fetchone()
        return _row_to_document(row)

    def set_lifecycle(
        self,
        *,
        document_id: UUID,
        status: str,
        updated_by: str,
        reason: str = "",
    ) -> Document:
        if status not in {"active", "disabled", "deleted"}:
            raise ConfigError("生命周期只能是 active / disabled / deleted。")
        if not (updated_by or "").strip():
            raise ConfigError("启停/删除必须填写操作人。请传 --by。")
        if status in {"disabled", "deleted"} and not (reason or "").strip():
            raise ConfigError("停用或删除必须填写原因。请传 --reason。")
        assignments = ["lifecycle_status = %s", "updated_at = now()"]
        params: list = [status]
        if status == "disabled":
            assignments.extend(
                ["disabled_at = now()", "disabled_by = %s", "disabled_reason = %s"]
            )
            params.extend([updated_by.strip(), reason.strip()])
        elif status == "deleted":
            assignments.extend(
                ["deleted_at = now()", "deleted_by = %s", "deleted_reason = %s"]
            )
            params.extend([updated_by.strip(), reason.strip()])
        params.append(document_id)
        with self._db.connection() as conn:
            row = conn.execute(
                f"UPDATE kb_document SET {', '.join(assignments)} WHERE document_id = %s RETURNING *",
                params,
            ).fetchone()
            conn.commit()
        if not row:
            raise ConfigError(f"找不到文档 {document_id}。请检查 --document-id。")
        return _row_to_document(row)

    def set_validity(
        self,
        *,
        document_id: UUID,
        effective_from: date | None,
        effective_to: date | None,
    ) -> Document:
        validate_effective_range(effective_from, effective_to, source="有效期")
        with self._db.connection() as conn:
            row = conn.execute(
                """
                UPDATE kb_document
                SET effective_from = %s, effective_to = %s, updated_at = now()
                WHERE document_id = %s
                RETURNING *
                """,
                (effective_from, effective_to, document_id),
            ).fetchone()
            conn.commit()
        if not row:
            raise ConfigError(f"找不到文档 {document_id}。请检查 --document-id。")
        return _row_to_document(row)

    def purge(self, document_id: UUID) -> None:
        with self._db.connection() as conn:
            conn.execute("DELETE FROM kb_chunk WHERE document_id = %s", (document_id,))
            deleted = conn.execute(
                "DELETE FROM kb_document WHERE document_id = %s",
                (document_id,),
            )
            conn.commit()
            if not deleted.rowcount:
                raise ConfigError(f"找不到文档 {document_id}。")

    def latest_run(self, knowledge_base_id: UUID, document_id: UUID) -> dict | None:
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM kb_ingest_run
                WHERE knowledge_base_id = %s AND document_id = %s
                ORDER BY started_at DESC
                LIMIT 1
                """,
                (knowledge_base_id, document_id),
            ).fetchone()
        return dict(row) if row else None


def _row_to_document(row) -> Document:
    return Document(
        document_id=row["document_id"],
        knowledge_base_id=row["knowledge_base_id"],
        tenant_id=row["tenant_id"],
        store_id=row["store_id"],
        title=row["title"],
        source_uri=row["source_uri"],
        uploaded_by=row["uploaded_by"],
        content_hash=row["content_hash"],
        doc_key=row["doc_key"] or "",
        version_label=row["version_label"] if "version_label" in row else "",
        uploaded_at=row["uploaded_at"] if "uploaded_at" in row else None,
        effective_from=row["effective_from"],
        effective_to=row["effective_to"],
        lifecycle_status=row["lifecycle_status"] if "lifecycle_status" in row else "active",
        disabled_at=row["disabled_at"] if "disabled_at" in row else None,
        disabled_by=row["disabled_by"] if "disabled_by" in row else "",
        disabled_reason=row["disabled_reason"] if "disabled_reason" in row else "",
        deleted_at=row["deleted_at"] if "deleted_at" in row else None,
        deleted_by=row["deleted_by"] if "deleted_by" in row else "",
        deleted_reason=row["deleted_reason"] if "deleted_reason" in row else "",
        metadata=dict(row["metadata"] or {}),
        updated_at=row.get("updated_at"),
    )
