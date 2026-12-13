"""创建知识库和切块规则。已存在则返回现有 id，不静默改规则。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import KnowledgeError
from agent_app.knowledge.factory import build_ingestor


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="初始化知识库和切块规则")
    parser.add_argument("--tenant", default="demo")
    parser.add_argument("--store", default="store-1")
    parser.add_argument("--name", default="退款政策")
    parser.add_argument("--description", default="")
    parser.add_argument("--rule-mode", choices=["default", "custom"], default="default")
    parser.add_argument("--by", default="", help="创建人")
    parser.add_argument("--chunk-size", type=int, default=None)
    parser.add_argument("--min-chunk-size", type=int, default=None)
    parser.add_argument("--max-chunk-size", type=int, default=None)
    parser.add_argument("--overlap", type=int, default=None)
    parser.add_argument("--max-overlap-ratio", type=float, default=None)
    parser.add_argument("--table-policy", default=None)
    parser.add_argument("--code-block-policy", default=None)
    parser.add_argument("--separators", default="", help="JSON 数组，仅 custom")
    args = parser.parse_args(argv)
    try:
        separators = json.loads(args.separators) if args.separators else None
        ingestor = build_ingestor(load_settings())
        kb, rule = ingestor.ensure_knowledge_base(
            tenant_id=args.tenant,
            store_id=args.store,
            name=args.name,
            description=args.description,
            mode=args.rule_mode,
            updated_by=args.by,
            chunk_size=args.chunk_size,
            min_chunk_size=args.min_chunk_size,
            max_chunk_size=args.max_chunk_size,
            overlap=args.overlap,
            max_overlap_ratio=args.max_overlap_ratio,
            table_policy=args.table_policy,
            code_block_policy=args.code_block_policy,
            separators=separators,
        )
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    print(f"knowledge_base_id={kb.knowledge_base_id}")
    print(f"rule_id={rule.rule_id}")
    print(f"rule_mode={rule.mode}")
    print(
        f"chunk_size={rule.chunk_size} min={rule.min_chunk_size} "
        f"max={rule.max_chunk_size} overlap={rule.chunk_overlap}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
