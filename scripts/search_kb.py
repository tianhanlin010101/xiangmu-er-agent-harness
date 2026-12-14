"""对比全文 / 向量 / 融合三种检索。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_retriever, parse_kb_ids


def _print(title: str, hits) -> None:
    print(f"== {title} ==")
    if not hits:
        print("无命中。")
        return
    for index, hit in enumerate(hits, start=1):
        print(
            f"{index} | {hit.score:.4f} | {hit.fts_rank} | {hit.vector_rank} | "
            f"{hit.heading} | {hit.chunk_id}"
        )
        preview = hit.content.replace("\n", " ").strip()
        if len(preview) > 120:
            preview = preview[:120] + "…"
        print(f"   {preview}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识库混合检索")
    parser.add_argument("--query", required=True)
    parser.add_argument("--kb-id", action="append", default=[])
    parser.add_argument(
        "--mode", choices=["fts", "vector", "hybrid"], default="hybrid"
    )
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--pool", type=int, default=20)
    parser.add_argument("--w-vec", type=float, default=None, help="覆盖向量权重")
    parser.add_argument("--w-fts", type=float, default=None, help="覆盖关键词权重")
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        kb_ids = [UUID(item) for item in args.kb_id] if args.kb_id else parse_kb_ids(
            settings.kb_ids
        )
        if not kb_ids:
            print("失败：请指定 --kb-id 或在 .env 填写 KB_IDS。")
            return 1
        retriever = build_retriever(
            settings, pool=args.pool, w_fts=args.w_fts, w_vec=args.w_vec
        )
        if retriever is None:
            print("失败：未配置 POSTGRES_DSN。")
            return 2
        try:
            modes = ("fts", "vector", "hybrid") if args.mode == "hybrid" else (args.mode,)
            if "hybrid" in modes:
                print(
                    f"权重：向量 {retriever.w_vec:.2f} / 关键词 {retriever.w_fts:.2f}"
                )
            for mode in modes:
                hits = retriever.search(
                    query=args.query,
                    knowledge_base_ids=kb_ids,
                    limit=args.limit,
                    mode=mode,
                )
                _print(mode, hits)
        finally:
            retriever.close()
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
