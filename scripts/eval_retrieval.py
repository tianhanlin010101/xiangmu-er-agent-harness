"""只读评测：top-k 命中期望章节。不写库。"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_retriever, parse_kb_ids


def _norm(text: str) -> str:
    return re.sub(r"^\d+(\.\d+)*[\.\s、]*", "", (text or "").strip())


def _match(heading: str, expected: list[str]) -> bool:
    h = _norm(heading)
    return any(_norm(item) == h for item in expected if item)


def _hit_rank(hits, expected: list[str]) -> tuple[int | None, str]:
    top1 = hits[0].heading if hits else ""
    for index, hit in enumerate(hits, start=1):
        if _match(hit.heading or "", expected):
            return index, top1
    return None, top1


def _compare_baseline(path: Path, report: dict) -> int:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"失败：读不了基线 {path}（{exc}）")
        return 1
    if not isinstance(baseline, dict):
        print(f"失败：基线不是对象：{path}")
        return 1
    failures: list[str] = []
    for key in ("recall_at_k", "mrr"):
        if key not in baseline:
            continue
        actual = float(report[key])
        wanted = float(baseline[key])
        if actual + 1e-9 < wanted:
            failures.append(f"{key} {actual:.4f} < 基线 {wanted:.4f}")
    for key in ("neg_hits", "neg_hit_rate"):
        if key not in baseline:
            continue
        actual = float(report[key])
        wanted = float(baseline[key])
        if actual > wanted + 1e-9:
            failures.append(f"{key} {actual:.4f} > 基线 {wanted:.4f}")
    if failures:
        print("低于检索基线：" + "；".join(failures))
        return 1
    print(f"达到检索基线 {path}")
    return 0


def suggest_threshold(pos: list[float], neg: list[float]) -> float | None:
    """正负可分才返回中点；否则 None。"""
    if not pos or not neg:
        return None
    pos_min, neg_max = min(pos), max(neg)
    if pos_min <= neg_max:
        return None
    return (pos_min + neg_max) / 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测知识库检索 recall@k / MRR")
    parser.add_argument("--kb-id", action="append", default=[])
    parser.add_argument(
        "--file",
        default=str(ROOT / "tests" / "fixtures" / "kb_eval.json"),
    )
    parser.add_argument("--k", type=int, default=0)
    parser.add_argument("--pool", type=int, default=20)
    parser.add_argument(
        "--mode", choices=["fts", "vector", "hybrid"], default="hybrid"
    )
    parser.add_argument("--w-vec", type=float, default=None)
    parser.add_argument("--w-fts", type=float, default=None)
    parser.add_argument("--threshold", type=float, default=None)
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--baseline", default="", help="基线 JSON；低于 recall/MRR 或高于误命中则失败")
    parser.add_argument("--report", default="", help="把本次指标写成 JSON")
    args = parser.parse_args(argv)
    path = Path(args.file)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        queries = payload.get("queries") or []
        k = args.k or int(payload.get("k") or 5)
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
            hits_n = 0
            mrr = 0.0
            pos_n = 0
            neg_n = 0
            neg_hits = 0
            pos_vecs: list[float] = []
            neg_vecs: list[float] = []
            print(
                f"{'query':<32} {'rank':<5} {'hit':<4} {'score':<8} {'vec':<8} top1_heading"
            )
            for item in queries:
                query = item["query"]
                answerable = bool(item.get("answerable", True))
                expected = list(item.get("expected_headings") or [])
                hits = retriever.search(
                    query=query,
                    knowledge_base_ids=kb_ids,
                    limit=k,
                    mode=args.mode,
                )
                if args.threshold is not None:
                    hits = [
                        hit
                        for hit in hits
                        if (hit.vector_score or 0) >= args.threshold
                    ]
                vec_score = (
                    (hits[0].vector_score or 0.0) if hits else 0.0
                )
                rrf = hits[0].score if hits else 0.0
                if answerable:
                    pos_n += 1
                    if hits:
                        pos_vecs.append(vec_score)
                    rank, top1 = _hit_rank(hits, expected)
                    ok = rank is not None
                    if ok:
                        hits_n += 1
                        mrr += 1.0 / rank
                    print(
                        f"{query:<32} {str(rank or '-'):<5} {'Y' if ok else 'N':<4} "
                        f"{rrf:<8.4f} {vec_score:<8.4f} {top1}"
                    )
                else:
                    neg_n += 1
                    if hits:
                        neg_hits += 1
                        neg_vecs.append(vec_score)
                    top1 = hits[0].heading if hits else ""
                    print(
                        f"{query:<32} {'-':<5} {'-':<4} "
                        f"{rrf:<8.4f} {vec_score:<8.4f} {top1}"
                    )
            recall = hits_n / pos_n if pos_n else 0.0
            mrr = mrr / pos_n if pos_n else 0.0
            neg_hit_rate = neg_hits / neg_n if neg_n else 0.0
            neg_max_vec = max(neg_vecs) if neg_vecs else 0.0
            print("-" * 86)
            summary = (
                f"recall@{k} = {hits_n}/{pos_n} = {recall:.2f}   MRR = {mrr:.2f}   "
                f"mode={args.mode}   neg_hits={neg_hits}/{neg_n}={neg_hit_rate:.2f}   "
                f"neg_max_vec={neg_max_vec:.4f}"
            )
            if args.mode == "hybrid":
                summary += (
                    f"  权重：向量 {retriever.w_vec:.2f} / 关键词 {retriever.w_fts:.2f}"
                )
            print(summary)
            if neg_vecs and pos_vecs:
                pos_min = min(pos_vecs)
                suggested = suggest_threshold(pos_vecs, neg_vecs)
                print(f"负例向量最高分：{neg_max_vec:.4f}")
                print(f"正例向量最低分：{pos_min:.4f}")
                if suggested is not None:
                    print(f"建议阈值：{suggested:.4f}")
                else:
                    print(
                        f"正负不可分（pos_min={pos_min:.4f} <= "
                        f"neg_max={neg_max_vec:.4f}），需扩样例或换判定方式"
                    )
            elif not neg_vecs:
                print("负例无向量命中")
            report = {
                "k": k,
                "mode": args.mode,
                "recall_at_k": round(recall, 4),
                "mrr": round(mrr, 4),
                "neg_hits": neg_hits,
                "neg_hit_rate": round(neg_hit_rate, 4),
                "pos_n": pos_n,
                "neg_n": neg_n,
                "hits_n": hits_n,
            }
            print(json.dumps(report, ensure_ascii=False))
            if args.report:
                Path(args.report).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
            if args.strict and recall < 1:
                return 1
            if args.baseline:
                return _compare_baseline(Path(args.baseline), report)
        finally:
            retriever.close()
    except DatabaseUnavailable as exc:
        print(f"失败：{exc}")
        return 2
    except (KnowledgeError, ValueError, RuntimeError, OSError) as exc:
        print(f"失败：{exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
