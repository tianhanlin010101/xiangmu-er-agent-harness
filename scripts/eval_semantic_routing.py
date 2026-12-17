"""离线评测：语义硬路由。不调模型、不连数据库。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import semantic_gate


def _load_cases(path: Path) -> list[dict]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    cases = payload.get("cases") if isinstance(payload, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError(f"用例文件缺少 cases：{path}")
    loaded: list[dict] = []
    for index, raw in enumerate(cases):
        if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
            raise ValueError(f"用例 {index} 缺少 id")
        if not str(raw.get("question") or "").strip():
            raise ValueError(f"用例 {raw.get('id')} 缺少 question")
        expect = raw.get("expect") if isinstance(raw.get("expect"), dict) else {}
        history = raw.get("history") if isinstance(raw.get("history"), list) else []
        loaded.append(
            {
                "id": str(raw["id"]).strip(),
                "question": str(raw["question"]).strip(),
                "history": history,
                "expect": expect,
            }
        )
    return loaded


def _metric_ids(out: dict) -> set[str]:
    return {str(item.get("metric_id") or "") for item in (out.get("metric_candidates") or [])}


def _judge(expect: dict, out: dict) -> list[str]:
    reasons: list[str] = []
    actual_route = str(out.get("semantic_route") or "")
    wanted_route = expect.get("route")
    if wanted_route is not None and actual_route != wanted_route:
        reasons.append(f"route 期望 {wanted_route} 实际 {actual_route or '-'}")
    if "metric_id" in expect:
        actual_id = str(out.get("metric_id") or "")
        if actual_id != str(expect["metric_id"]):
            reasons.append(f"metric_id 期望 {expect['metric_id']} 实际 {actual_id or '-'}")
    if "metric_ids" in expect:
        wanted = {str(item) for item in expect["metric_ids"]}
        actual = _metric_ids(out)
        if actual != wanted:
            reasons.append(f"candidates 期望 {sorted(wanted)} 实际 {sorted(actual)}")
    if "period" in expect:
        actual_period = str(out.get("semantic_period") or "")
        if actual_period != str(expect["period"]):
            reasons.append(f"period 期望 {expect['period']} 实际 {actual_period or '-'}")
    if "assumed" in expect:
        actual_assumed = bool(out.get("semantic_period_assumed"))
        if actual_assumed != bool(expect["assumed"]):
            reasons.append(f"assumed 期望 {expect['assumed']} 实际 {actual_assumed}")
    for needle in expect.get("reason_contains") or []:
        reason = str(out.get("semantic_refuse_reason") or "")
        if str(needle) not in reason:
            reasons.append(f"reason 应包含 {needle!r} 实际 {reason or '-'}")
    return reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="评测语义硬路由")
    parser.add_argument(
        "--cases",
        default=str(ROOT / "evals" / "semantic_routing.json"),
        help="用例 JSON 路径",
    )
    args = parser.parse_args(argv)
    try:
        cases = _load_cases(Path(args.cases))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(str(exc))
        return 1

    settings = Settings(
        llm_api_key="ci-dummy",
        postgres_dsn="",
        mcp_config="",
        kb_ids="",
        semantic_enabled=True,
    )
    deps = build_deps(settings, model=object())
    failed = 0
    for index, case in enumerate(cases):
        ctx = RunContext(
            tenant_id="demo",
            store_id="store-1",
            session_id=f"eval-route-{index}",
            request_id=f"r-{index}",
        )
        for turn in case["history"]:
            if not isinstance(turn, dict):
                continue
            deps.memory.record_turn(
                ctx, str(turn.get("user") or ""), str(turn.get("assistant") or "")
            )
        state = {"messages": [HumanMessage(content=case["question"])]}
        config: RunnableConfig = {"configurable": {"ctx": ctx}}
        out = semantic_gate(state, config, deps=deps)
        reasons = _judge(case["expect"], out)
        if reasons:
            failed += 1
            print(f"[FAIL] {case['id']} {'；'.join(reasons)}")
            print(f"       实际 route={out.get('semantic_route')} metric_id={out.get('metric_id')}")
        else:
            print(f"[PASS] {case['id']} route={out.get('semantic_route')}")
    print(f"pass {len(cases) - failed}/{len(cases)}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
