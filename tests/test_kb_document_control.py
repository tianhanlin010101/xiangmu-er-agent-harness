from __future__ import annotations

from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import ConfigError, DatabaseUnavailable, ParseError
from agent_app.knowledge.factory import build_ingestor

ROOT = Path(__file__).resolve().parents[1]
REFUND = ROOT / "knowledge" / "refund-policy.md"


def _open():
    settings = load_settings()
    if not settings.postgres_dsn.strip():
        pytest.skip("未配置 POSTGRES_DSN")
    try:
        return build_ingestor(settings)
    except DatabaseUnavailable as exc:
        pytest.skip(f"PostgreSQL 不可用（{exc}）")


@pytest.mark.integration
def test_lifecycle_and_validity_are_manual() -> None:
    ingestor = _open()
    kb, _rule = ingestor.ensure_knowledge_base(
        tenant_id="demo", store_id="store-1", name=f"生命-{uuid4().hex[:8]}"
    )
    uploaded = ingestor.ingest_file(
        kb_id=kb.knowledge_base_id, file=REFUND, uploaded_by="alice"
    )
    doc = uploaded.document
    assert doc.lifecycle_status == "active"
    assert doc.effective_from == date(2026, 1, 1)

    disabled = ingestor.documents.set_lifecycle(
        document_id=doc.document_id,
        status="disabled",
        updated_by="bob",
        reason="口径待审",
    )
    assert disabled.lifecycle_status == "disabled"
    assert disabled.disabled_by == "bob"
    assert disabled.disabled_reason == "口径待审"
    assert disabled.disabled_at is not None
    chunks = ingestor.chunks.list_for_document(doc.document_id)
    assert chunks

    enabled = ingestor.documents.set_lifecycle(
        document_id=doc.document_id,
        status="active",
        updated_by="bob",
    )
    assert enabled.lifecycle_status == "active"

    deleted = ingestor.documents.set_lifecycle(
        document_id=doc.document_id,
        status="deleted",
        updated_by="bob",
        reason="作废",
    )
    assert deleted.lifecycle_status == "deleted"
    assert deleted.deleted_reason == "作废"
    assert ingestor.chunks.list_for_document(doc.document_id)

    with pytest.raises(ParseError, match="早于"):
        ingestor.documents.set_validity(
            document_id=doc.document_id,
            effective_from=date(2026, 12, 1),
            effective_to=date(2026, 1, 1),
        )
    valid = ingestor.documents.set_validity(
        document_id=doc.document_id,
        effective_from=date(2026, 1, 1),
        effective_to=date(2026, 6, 30),
    )
    assert valid.effective_to == date(2026, 6, 30)
    assert valid.lifecycle_status == "deleted"

    with pytest.raises(ConfigError, match="原因"):
        ingestor.documents.set_lifecycle(
            document_id=doc.document_id,
            status="disabled",
            updated_by="bob",
            reason="",
        )
