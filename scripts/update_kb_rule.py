"""修改知识库当前切块规则。不自动重切旧文档。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_ingestor


def _bool(text: str) -> bool:
    value = text.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"无法把 {text} 当成布尔值。请用 true/false。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="更新知识库切块规则")
    parser.add_argument("--kb-id", required=True)
    parser.add_argument("--by", required=True, help="操作人")
    parser.add_argument("--chunk-size", type=int, default=None)
    parser.add_argument("--min-chunk-size", type=int, default=None)
    parser.add_argument("--max-chunk-size", type=int, default=None)
    parser.add_argument("--overlap", type=int, default=None)
    parser.add_argument("--max-overlap-ratio", type=float, default=None)
    parser.add_argument("--table-policy", default=None)
    parser.add_argument("--code-block-policy", default=None)
    parser.add_argument("--keep-separator", default=None)
    parser.add_argument("--trim-whitespace", default=None)
    parser.add_argument("--heading-levels", default="", help="例如 2,3")
    parser.add_argument("--separators", default="", help="JSON 数组")
    args = parser.parse_args(argv)
    changes: dict = {"updated_by": args.by.strip()}
    if args.chunk_size is not None:
        changes["chunk_size"] = args.chunk_size
    if args.min_chunk_size is not None:
        changes["min_chunk_size"] = args.min_chunk_size
    if args.max_chunk_size is not None:
        changes["max_chunk_size"] = args.max_chunk_size
    if args.overlap is not None:
        changes["chunk_overlap"] = args.overlap
    if args.max_overlap_ratio is not None:
        changes["max_overlap_ratio"] = args.max_overlap_ratio
    if args.table_policy is not None:
        changes["table_policy"] = args.table_policy
    if args.code_block_policy is not None:
        changes["code_block_policy"] = args.code_block_policy
    if args.keep_separator is not None:
        changes["keep_separator"] = _bool(args.keep_separator)
    if args.trim_whitespace is not None:
        changes["trim_whitespace"] = _bool(args.trim_whitespace)
    if args.heading_levels:
        changes["heading_levels"] = [int(item) for item in args.heading_levels.split(",")]
    if args.separators:
        changes["separators"] = json.loads(args.separators)
    if len(changes) == 1:
        print("失败：请至少改一个规则字段。")
        return 1
    try:
        ingestor = build_ingestor(load_settings())
        rule = ingestor.rules.update_current(UUID(args.kb_id), **changes)
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError) as exc:
        print(f"失败：{exc}")
        return 1
    print(f"rule_id={rule.rule_id}  mode={rule.mode}  by={rule.updated_by}")
    print(
        f"chunk_size={rule.chunk_size} min={rule.min_chunk_size} "
        f"max={rule.max_chunk_size} overlap={rule.chunk_overlap}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
