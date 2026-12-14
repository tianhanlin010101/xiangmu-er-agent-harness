"""Weaviate 集合 KbChunk_v1_1024：写入对象，并按向量近邻检索。"""

from __future__ import annotations

from urllib.parse import urlparse
from uuid import UUID

from agent_app.knowledge.exceptions import WeaviateUnavailable

CONNECT_TIMEOUT = 5


def _as_uuid(value) -> UUID:
    return value if isinstance(value, UUID) else UUID(str(value))


def _vector_length(vector) -> int:
    if vector is None:
        return 0
    if isinstance(vector, dict):
        if "default" in vector:
            return len(vector["default"] or [])
        if vector:
            first = next(iter(vector.values()))
            return len(first or [])
        return 0
    return len(vector)


class WeaviateStore:
    def __init__(self, url: str, grpc_port: int, collection: str) -> None:
        self.url = url
        self.grpc_port = grpc_port
        self.collection = collection
        self._dim: int | None = None
        self._client = self._connect()

    def _connect(self):
        import weaviate
        from weaviate.classes.init import AdditionalConfig, Timeout

        parsed = urlparse(self.url)
        host = parsed.hostname or "127.0.0.1"
        default_port = 443 if parsed.scheme == "https" else 8080
        port = parsed.port or default_port
        secure = parsed.scheme == "https"
        try:
            return weaviate.connect_to_custom(
                http_host=host,
                http_port=port,
                http_secure=secure,
                grpc_host=host,
                grpc_port=self.grpc_port,
                grpc_secure=secure,
                additional_config=AdditionalConfig(
                    timeout=Timeout(init=CONNECT_TIMEOUT, query=30, insert=60)
                ),
                skip_init_checks=False,
            )
        except WeaviateUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            raise WeaviateUnavailable(
                f"连不上 Weaviate（{exc}）。请确认 {self.url} 可访问，"
                f"且 gRPC 端口 {self.grpc_port} 已转发。"
            ) from exc

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def drop_collection(self) -> None:
        if self._client is not None and self._client.collections.exists(self.collection):
            self._client.collections.delete(self.collection)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def ensure_collection(self) -> None:
        from weaviate.classes.config import (
            Configure,
            DataType,
            Property,
            VectorDistances,
        )

        if self._client.collections.exists(self.collection):
            self._dim = self._sample_vector_dim()
            return
        self._client.collections.create(
            name=self.collection,
            vector_config=Configure.Vectors.self_provided(
                vector_index_config=Configure.VectorIndex.hnsw(
                    distance_metric=VectorDistances.COSINE
                )
            ),
            properties=[
                Property(
                    name="knowledge_base_id",
                    data_type=DataType.TEXT,
                    index_filterable=True,
                    index_searchable=False,
                    skip_vectorization=True,
                ),
                Property(
                    name="document_id",
                    data_type=DataType.TEXT,
                    index_filterable=True,
                    index_searchable=False,
                    skip_vectorization=True,
                ),
                Property(
                    name="chunk_id",
                    data_type=DataType.TEXT,
                    index_filterable=True,
                    index_searchable=False,
                    skip_vectorization=True,
                ),
                Property(
                    name="content",
                    data_type=DataType.TEXT,
                    index_filterable=False,
                    index_searchable=False,
                    skip_vectorization=True,
                ),
            ],
        )

    def upsert_many(
        self, rows: list[dict], vectors: list[list[float]]
    ) -> tuple[int, list[str]]:
        if len(rows) != len(vectors):
            raise ValueError(
                f"rows 与 vectors 长度不一致（{len(rows)} / {len(vectors)}）。"
            )
        if not rows:
            return 0, []
        self._guard_dimensions(vectors)
        collection = self._client.collections.get(self.collection)
        ok = 0
        errors: list[str] = []
        for row, vector in zip(rows, vectors, strict=True):
            chunk_id = str(row["chunk_id"])
            uuid = _as_uuid(row["chunk_id"])
            properties = {
                "knowledge_base_id": str(row["knowledge_base_id"]),
                "document_id": str(row["document_id"]),
                "chunk_id": chunk_id,
                "content": row["content"],
            }
            try:
                if collection.data.exists(uuid):
                    collection.data.replace(
                        uuid=uuid, properties=properties, vector=vector
                    )
                else:
                    collection.data.insert(
                        uuid=uuid, properties=properties, vector=vector
                    )
                ok += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{chunk_id}: {exc}")
        if ok and self._dim is None:
            self._dim = len(vectors[0])
        return ok, errors

    def delete_document(self, document_id: str) -> int:
        from weaviate.classes.query import Filter

        if not self._client.collections.exists(self.collection):
            return 0
        collection = self._client.collections.get(self.collection)
        result = collection.data.delete_many(
            where=Filter.by_property("document_id").equal(str(document_id))
        )
        if result is None:
            return 0
        successful = getattr(result, "successful", None)
        if successful is not None:
            return int(successful)
        matches = getattr(result, "matches", 0) or 0
        return int(matches)

    def search(
        self,
        *,
        vector: list[float],
        knowledge_base_ids: list[UUID] | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """返回 [{"chunk_id": UUID, "score": float}]，按距离升序。不滤生命周期。"""
        if not vector or limit < 1:
            return []
        if knowledge_base_ids is not None and not knowledge_base_ids:
            return []
        if not self._client.collections.exists(self.collection):
            return []
        from weaviate.classes.query import Filter, MetadataQuery

        collection = self._client.collections.get(self.collection)
        kwargs: dict = {
            "limit": limit,
            "return_properties": ["chunk_id"],
            "return_metadata": MetadataQuery(distance=True),
        }
        if knowledge_base_ids is not None:
            kwargs["filters"] = Filter.by_property("knowledge_base_id").contains_any(
                [str(item) for item in knowledge_base_ids]
            )
        try:
            response = collection.query.near_vector(vector, **kwargs)
        except Exception as exc:  # noqa: BLE001
            raise WeaviateUnavailable(
                f"Weaviate 检索失败（{exc}）。请确认 {self.url} 可访问。"
            ) from exc
        hits: list[dict] = []
        for obj in getattr(response, "objects", None) or []:
            props = obj.properties or {}
            raw = props.get("chunk_id") or obj.uuid
            try:
                chunk_id = _as_uuid(raw)
            except (TypeError, ValueError):
                continue
            distance = None
            if obj.metadata is not None:
                distance = getattr(obj.metadata, "distance", None)
            score = 0.0 if distance is None else 1.0 - float(distance)
            hits.append({"chunk_id": chunk_id, "score": score})
        return hits

    def count(self, knowledge_base_id: str | None = None) -> int:
        from weaviate.classes.query import Filter

        if not self._client.collections.exists(self.collection):
            return 0
        collection = self._client.collections.get(self.collection)
        if knowledge_base_id:
            response = collection.aggregate.over_all(
                total_count=True,
                filters=Filter.by_property("knowledge_base_id").equal(
                    str(knowledge_base_id)
                ),
            )
        else:
            response = collection.aggregate.over_all(total_count=True)
        return int(response.total_count or 0)

    def _guard_dimensions(self, vectors: list[list[float]]) -> None:
        dims = {len(vector) for vector in vectors}
        if len(dims) != 1:
            raise ValueError("同一批向量维度不一致。请检查 embedder 输出。")
        batch_dim = dims.pop()
        expected = self._dim if self._dim is not None else self._sample_vector_dim()
        if expected is not None and batch_dim != expected:
            raise ValueError(
                f"向量维度 {batch_dim} 与集合 {expected} 不一致。"
                "请改 WEAVIATE_COLLECTION 或 embedding_dim，不要静默写入。"
            )
        if self._dim is None:
            self._dim = expected or batch_dim

    def _sample_vector_dim(self) -> int | None:
        if not self._client.collections.exists(self.collection):
            return None
        collection = self._client.collections.get(self.collection)
        response = collection.query.fetch_objects(limit=1, include_vector=True)
        objects = getattr(response, "objects", None) or []
        if not objects:
            return None
        length = _vector_length(objects[0].vector)
        return length or None
