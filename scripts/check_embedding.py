"""调一次 embedding，确认 key、模型名和维度。"""

from __future__ import annotations

import sys
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.embeddings import build_embedder
from agent_app.knowledge.exceptions import ConfigError, EmbeddingError, KnowledgeError


def main(argv: list[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings()
        embedder = build_embedder(settings)
        started = perf_counter()
        vectors = embedder.embed(["知识库向量自检"])
        elapsed_ms = int((perf_counter() - started) * 1000)
    except (ConfigError, EmbeddingError, KnowledgeError, RuntimeError, ValueError) as exc:
        print(f"失败：{exc}")
        return 1
    if not vectors:
        print("失败：模型没有返回向量。请核对 EMBEDDING_MODEL。")
        return 1
    dim = len(vectors[0])
    print(f"model={embedder.model} dim={dim} 用时 {elapsed_ms} ms")
    if dim != settings.embedding_dim:
        print(
            f"失败：返回维度 {dim} 与配置 EMBEDDING_DIM={settings.embedding_dim} 不一致。"
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
