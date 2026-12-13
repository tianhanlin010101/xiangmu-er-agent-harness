from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from agent_app.config import Settings
from agent_app.knowledge.embeddings import (
    FakeEmbedder,
    batched,
    embedding_text,
    embedding_version,
)


def test_embedding_text_contains_title_and_path() -> None:
    text = embedding_text(
        title="退款政策",
        heading_path=["七天无理由", "适用范围"],
        content="收到商品七天内可退。",
    )
    assert text.startswith("退款政策 > 七天无理由 > 适用范围")
    assert "\n\n" in text
    assert text.endswith("收到商品七天内可退。")
    assert embedding_version() == "v1"


def test_embedding_text_rejects_unknown_version() -> None:
    with pytest.raises(ValueError, match="未知"):
        embedding_text(
            title="退款政策",
            heading_path=[],
            content="正文",
            input_version="v9",
        )


def test_fake_embedder_is_deterministic_and_normalized() -> None:
    embedder = FakeEmbedder(dim=32)
    first = embedder.embed(["同一段"])[0]
    second = embedder.embed(["同一段"])[0]
    other = embedder.embed(["另一段"])[0]
    assert first == second
    assert first != other
    assert len(first) == 32
    assert abs(math.sqrt(sum(x * x for x in first)) - 1.0) < 1e-6


def test_embedding_batches_respect_size() -> None:
    batches = list(batched(["a", "b", "c", "d", "e"], 2))
    assert [len(item) for item in batches] == [2, 2, 1]
    assert batches[0] == ["a", "b"]


def test_settings_require_key_when_enabled() -> None:
    with pytest.raises(ValidationError, match="EMBEDDING_API_KEY"):
        Settings(
            llm_api_key="sk-test",
            embedding_enabled=True,
            embedding_base_url="https://api.siliconflow.cn/v1",
            embedding_model="BAAI/bge-m3",
            embedding_api_key=None,
        )
    with pytest.raises(ValidationError, match="64"):
        Settings(llm_api_key="sk-test", embedding_dim=8)
    ok = Settings(
        llm_api_key="sk-test",
        embedding_enabled=False,
        embedding_api_key=None,
    )
    assert ok.embedding_enabled is False
    assert ok.weaviate_collection == "KbChunk_v1_1024"
