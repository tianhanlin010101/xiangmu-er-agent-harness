"""在线评测：工具命中、禁用工具、关键词、轮数。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_app.config import load_settings
from agent_app.container import build_deps, get_graph
from agent_app.deps import RunContext
from agent_app.guardrails.permissions import permissions_for

import agent_app.graph.builder  # noqa: F401

CASES = Path(__file__).with_name("cases.jsonl")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=0, help="只跑前 N 条，0 表示全部")
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
        deps = build_deps(settings)
    except (RuntimeError, ValueError) as exc:
        print(str(exc))
        return 1

    graph = get_graph("ops", deps)
    cases = _load_cases()
    if args.limit:
        cases = cases[: args.limit]

    failed = 0
    for case in cases:
        ok, detail = _run_case(graph, deps, case)
        if not ok:
            failed += 1
        print(f"{'OK' if ok else 'FAIL'}  {case['id']}  {detail}")
    print(f"{len(cases) - failed}/{len(cases)} passed")
    return 1 if failed else 0


def _load_cases() -> list[dict]:
    rows = []
    for line in CASES.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _run_case(graph, deps, case: dict) -> tuple[bool, str]:
    ctx = RunContext(
        tenant_id="demo",
        store_id="store-1",
        operator_id="eval",
        role=case["role"],
        permissions=permissions_for(case["role"]),
        request_id=case["id"],
        session_id=f"eval-{case['id']}",
    )
    result = graph.invoke(
        {"messages": [HumanMessage(content=case["q"])]},
        {
            "configurable": {"thread_id": ctx.session_id, "ctx": ctx},
            "recursion_limit": min(deps.settings.agent_max_steps, 8),
        },
    )
    messages = result["messages"]
    called: list[str] = []
    agent_rounds = 0
    blobs: list[str] = []
    for item in messages:
        content = item.content if isinstance(getattr(item, "content", None), str) else str(getattr(item, "content", ""))
        blobs.append(content)
        if isinstance(item, AIMessage):
            agent_rounds += 1
            for call in item.tool_calls or []:
                called.append(call["name"])
        if isinstance(item, ToolMessage):
            blobs.append(content)
    text = "\n".join(blobs)
    errors: list[str] = []
    expect = case.get("expect_tools") or []
    deny_prompt = "无权" in (case.get("expect_keywords") or [])
    if expect and not deny_prompt and not (set(expect) & set(called)):
        errors.append(f"expected one of {expect}, got {called}")
    for name in case.get("forbid_tools") or []:
        if name in called:
            errors.append(f"forbid {name}")
    for word in case.get("expect_keywords") or []:
        if word not in text:
            errors.append(f"missing keyword {word}")
    if agent_rounds > 3:
        errors.append(f"rounds {agent_rounds} > 3")
    if errors:
        return False, "; ".join(errors)
    return True, f"tools={called}"


if __name__ == "__main__":
    raise SystemExit(main())
