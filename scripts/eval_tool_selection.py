"""只读评测：真实模型是否选对工具/技能。不写记忆、不改生产。"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langchain_core.messages import AIMessage, HumanMessage

from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.deps import Deps, RunContext
from agent_app.graph.builder import build_react
from agent_app.knowledge.exceptions import DatabaseUnavailable

_ARGS_LIMIT = 80


def _use_utf8_when_piped() -> None:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _call_name(call) -> str:
    if isinstance(call, dict):
        return str(call.get("name") or "")
    return str(getattr(call, "name", "") or "")


def _call_args(call) -> dict:
    if isinstance(call, dict):
        raw = call.get("args")
    else:
        raw = getattr(call, "args", None)
    return dict(raw) if isinstance(raw, dict) else {}


def _collect_calls(result) -> list[tuple[str, dict]]:
    collected: list[tuple[str, dict]] = []
    for message in result.get("messages") or []:
        if not isinstance(message, AIMessage):
            continue
        for call in getattr(message, "tool_calls", None) or []:
            name = _call_name(call)
            if name:
                collected.append((name, _call_args(call)))
    return collected


def _args_contain(actual: dict, expected: dict) -> bool:
    return all(key in actual and actual[key] == value for key, value in expected.items())


def _preview_args(args: dict) -> str:
    if not args:
        return ""
    text = json.dumps(args, ensure_ascii=False, sort_keys=True)
    text = text.replace("\n", " ")
    if len(text) > _ARGS_LIMIT:
        text = text[:_ARGS_LIMIT] + "…"
    return text


def _format_calls(calls: list[tuple[str, dict]]) -> str:
    if not calls:
        return "-"
    parts: list[str] = []
    for name, args in calls:
        preview = _preview_args(args)
        parts.append(f"{name} {preview}" if preview else name)
    return "; ".join(parts)


def _must_label(spec: dict) -> str:
    tools = [str(item) for item in (spec.get("tools") or [])]
    args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    if "skill" in tools and args.get("name"):
        return f"skill[{args['name']}]"
    return "/".join(tools) or "工具"


def _skip_reason(expect: dict, deps: Deps) -> str | None:
    missing: list[str] = []
    for spec in expect.get("must_calls") or []:
        if not isinstance(spec, dict):
            continue
        tools = [str(item) for item in (spec.get("tools") or [])]
        if not tools:
            continue
        if not any(name in deps.tool_map for name in tools):
            missing.append("缺少工具 " + "/".join(tools))
            continue
        args = spec.get("args") if isinstance(spec.get("args"), dict) else {}
        skill_name = args.get("name")
        if "skill" in tools and skill_name and deps.skills.body(str(skill_name)) is None:
            missing.append(f"缺少技能 {skill_name}")
    if missing:
        return "；".join(missing)
    return None


def _satisfies(calls: list[tuple[str, dict]], spec: dict) -> bool:
    tools = [str(item) for item in (spec.get("tools") or [])]
    expected = spec.get("args") if isinstance(spec.get("args"), dict) else {}
    return any(name in tools and _args_contain(args, expected) for name, args in calls)


def _judge(expect: dict, route: str, calls: list[tuple[str, dict]]) -> tuple[bool, str]:
    reasons: list[str] = []
    wanted_route = expect.get("route")
    if wanted_route is not None and route != wanted_route:
        reasons.append(f"route 期望 {wanted_route} 实际 {route or '-'}")
    if expect.get("expect_no_tools"):
        if calls:
            reasons.append("不应调用工具")
    else:
        for spec in expect.get("must_calls") or []:
            if isinstance(spec, dict) and not _satisfies(calls, spec):
                reasons.append(f"缺少 {_must_label(spec)}")
        forbidden = [str(item) for item in (expect.get("forbid_tools") or [])]
        hit = sorted({name for name, _args in calls if name in forbidden})
        if hit:
            reasons.append("禁止调用 " + ",".join(hit))
    return not reasons, "；".join(reasons)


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
        loaded.append(
            {
                "id": str(raw["id"]).strip(),
                "question": str(raw["question"]).strip(),
                "expect": expect,
            }
        )
    return loaded


def _run_case(graph, deps: Deps, question: str):
    ctx = RunContext(
        tenant_id="demo",
        store_id="store-1",
        session_id=uuid.uuid4().hex,
        request_id=uuid.uuid4().hex,
    )
    return graph.invoke(
        {"messages": [HumanMessage(content=question)], "memory_recall": False},
        {
            "configurable": {"ctx": ctx, "thread_id": ctx.session_id},
            "recursion_limit": deps.settings.agent_max_steps,
        },
    )


def main(argv: list[str] | None = None) -> int:
    _use_utf8_when_piped()
    parser = argparse.ArgumentParser(description="评测真实模型的工具选择")
    parser.add_argument(
        "--cases",
        default=str(ROOT / "evals" / "tool_selection.json"),
        help="用例 JSON 路径",
    )
    parser.add_argument("--repeat", type=int, default=1, help="每条用例重复次数")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        print("失败：--repeat 必须 >= 1")
        return 1

    deps = None
    try:
        try:
            cases = _load_cases(Path(args.cases))
            settings = load_settings()
            try:
                deps = build_deps(settings)
            except DatabaseUnavailable as exc:
                print(f"知识库不可用，已跳过 kb_search（{exc}）")
                settings = settings.model_copy(update={"kb_ids": ""})
                deps = build_deps(settings)
        except (OSError, json.JSONDecodeError, RuntimeError, ValueError) as exc:
            print(str(exc))
            return 1

        graph = build_react(deps)
        passed = 0
        skipped = 0
        failed = 0
        total = 0
        for case in cases:
            reason = _skip_reason(case["expect"], deps)
            if reason:
                print(f"[SKIP] {case['id']} {reason}")
                skipped += 1
                total += 1
                continue
            repeats = args.repeat
            for index in range(repeats):
                label = case["id"] if repeats == 1 else f"{case['id']}#{index + 1}"
                try:
                    result = _run_case(graph, deps, case["question"])
                    route = str(result.get("semantic_route") or "")
                    calls = _collect_calls(result)
                    ok, detail = _judge(case["expect"], route, calls)
                except Exception as exc:  # noqa: BLE001
                    route = "-"
                    calls = []
                    ok, detail = False, f"{type(exc).__name__}"
                total += 1
                rendered = _format_calls(calls)
                if ok:
                    passed += 1
                    print(f"[PASS] {label} route={route or '-'} calls={rendered}")
                else:
                    failed += 1
                    extra = f" ({detail})" if detail else ""
                    print(f"[FAIL] {label} route={route or '-'} calls={rendered}{extra}")
        print(f"pass {passed}/{total}, skipped {skipped}, repeat={args.repeat}")
        return 0 if failed == 0 and skipped == 0 else 1
    finally:
        if deps is not None:
            if deps.mcp_host is not None:
                deps.mcp_host.close()
            if deps.checkpointer is not None:
                deps.checkpointer.close()


if __name__ == "__main__":
    raise SystemExit(main())
