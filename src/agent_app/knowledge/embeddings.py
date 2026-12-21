"""拼 embedding 输入并调用 OpenAI 兼容接口。索引器专用，上传事务不调用。"""

from __future__ import annotations

import hashlib
import math
import struct
from collections.abc import Iterable, Iterator, Sequence
from typing import Protocol

from agent_app.config import Settings
from agent_app.knowledge.exceptions import ConfigError, EmbeddingError

INPUT_VERSION_V1 = "v1"


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


def embedding_version(input_version: str = INPUT_VERSION_V1) -> str:
    """用途：校验输入拼装版本。未知版本直接失败，避免 silently 混用。"""
    if input_version != INPUT_VERSION_V1:
        raise ValueError(
            f"未知 embedding 输入版本 {input_version}。当前只支持 {INPUT_VERSION_V1}。"
        )
    return input_version


def embedding_text(
    *,
    title: str,
    heading_path: Sequence[str],
    content: str,
    input_version: str = INPUT_VERSION_V1,
) -> str:
    """用途：把标题路径和正文拼成模型输入。标题不入库，只进向量。"""
    embedding_version(input_version)
    parts: list[str] = []
    head = (title or "").strip()
    if head:
        parts.append(head)
    for item in heading_path or []:
        text = str(item).strip()
        if not text:
            continue
        if parts and text == parts[0] and len(parts) == 1:
            continue
        parts.append(text)
    prefix = " > ".join(parts)
    body = content or ""
    if prefix:
        return f"{prefix}\n\n{body}".strip()
    return body.strip()


def batched(items: Iterable[str], size: int) -> Iterator[list[str]]:
    """用途：按批切开文本。索引器按 batch_size 领取，单测用来核对批大小。"""
    if size < 1:
        raise ValueError("batch_size 必须 >= 1。")
    batch: list[str] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _l2_normalize(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values)) or 1.0
    return [v / norm for v in values]


class FakeEmbedder:
    """确定性假向量：同文同向量，已 L2 归一化。测试用。"""

    def __init__(self, dim: int = 1024, input_version: str = INPUT_VERSION_V1) -> None:
        self.dim = dim
        self.input_version = input_version
        self.calls: list[list[str]] = []

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return [_vector_from_text(text, self.dim) for text in texts]


def _vector_from_text(text: str, dim: int) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    values: list[float] = []
    counter = 0
    while len(values) < dim:
        block = hashlib.sha256(digest + counter.to_bytes(4, "big")).digest()
        counter += 1
        for offset in range(0, 32, 4):
            if len(values) >= dim:
                break
            (raw,) = struct.unpack_from(">I", block, offset)
            values.append((raw / 4294967295.0) * 2.0 - 1.0)
    return _l2_normalize(values)


class OpenAICompatEmbedder:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        dim: int,
        timeout: float = 30.0,
        max_retries: int = 2,
        input_version: str = INPUT_VERSION_V1,
    ) -> None:
        from openai import OpenAI

        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dim = dim
        self.input_version = embedding_version(input_version)
        self._client = OpenAI(
            base_url=self.base_url,
            api_key=api_key,
            timeout=timeout,
            max_retries=max_retries,
        )

    def close(self) -> None:
        client = getattr(self, "_client", None)
        if client is None:
            return
        closer = getattr(client, "close", None)
        if callable(closer):
            closer()
        self._client = None  # type: ignore[assignment]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        try:
            response = self._client.embeddings.create(
                model=self.model, input=list(texts)
            )
        except Exception as exc:  # noqa: BLE001
            raise EmbeddingError(
                f"embedding 调用失败（{exc}）。"
                "请检查 EMBEDDING_BASE_URL / EMBEDDING_API_KEY / EMBEDDING_MODEL。"
            ) from exc
        ordered = sorted(response.data, key=lambda item: item.index)
        vectors = [list(item.embedding) for item in ordered]
        if len(vectors) != len(texts):
            raise EmbeddingError(
                f"embedding 返回 {len(vectors)} 条，输入 {len(texts)} 条。请缩小 batch 后重试。"
            )
        for vector in vectors:
            if len(vector) != self.dim:
                raise EmbeddingError(
                    f"返回维度 {len(vector)} 与配置 {self.dim} 不一致。"
                    "请核对 EMBEDDING_MODEL / EMBEDDING_DIM，或换 WEAVIATE_COLLECTION。"
                )
        return vectors


def build_embedder(settings: Settings) -> OpenAICompatEmbedder:
    """用途：脚本入口。缺 key 或地址时给出修复提示。"""
    key = ""
    if settings.embedding_api_key is not None:
        key = settings.embedding_api_key.get_secret_value().strip()
    if not settings.embedding_base_url.strip():
        raise ConfigError(
            "未配置 EMBEDDING_BASE_URL。请填写 https://api.siliconflow.cn/v1。"
        )
    if not key:
        raise ConfigError("未配置 EMBEDDING_API_KEY。请在 .env 填写硅基流动的 key。")
    if not settings.embedding_model.strip():
        raise ConfigError("未配置 EMBEDDING_MODEL。请填写 BAAI/bge-m3。")
    return OpenAICompatEmbedder(
        base_url=settings.embedding_base_url,
        api_key=key,
        model=settings.embedding_model,
        dim=settings.embedding_dim,
        timeout=settings.embedding_timeout,
        max_retries=settings.embedding_max_retries,
        input_version=settings.embedding_input_version,
    )
