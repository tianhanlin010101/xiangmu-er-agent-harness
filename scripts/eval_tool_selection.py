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
from agent_app.llm.factory import make_model

_ARGS_LIMIT = 80


def _dump_ai(message) -> dict:
    tool_calls = []
    for call in getattr(message, "tool_calls", None) or []:
        if isinstance(call, dict):
            tool_calls.append(
                {
                    "name": str(call.get("name") or ""),
                    "args": dict(call.get("args") or {})
                    if isinstance(call.get("args"), dict)
                    else {},
                    "id": str(call.get("id") or ""),
                    "type": str(call.get("type") or "tool_call"),
                }
            )
        else:
            raw_args = getattr(call, "args", None)
            tool_calls.append(
                {
                    "name": str(getattr(call, "name", "") or ""),
                    "args": dict(raw_args) if isinstance(raw_args, dict) else {},
                    "id": str(getattr(call, "id", "") or ""),
                    "type": "tool_call",
                }
            )
    content = getattr(message, "content", "")
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False)
    return {"content": content, "tool_calls": tool_calls}


def _load_ai(payload: dict) -> AIMessage:
    return AIMessage(
        content=str(payload.get("content") or ""),
        tool_calls=list(payload.get("tool_calls") or []),
    )


class ReplayChatModel:
    """按 case id 回放预先录制的 AIMessage，不创建真实模型。"""

    def __init__(self, cases: dict[str, list[dict]]) -> None:
        self.cases = cases
        self._case_id = ""
        self._index = 0

    @classmethod
    def from_path(cls, path: Path) -> ReplayChatModel:
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases = payload.get("cases") if isinstance(payload, dict) else None
        if not isinstance(cases, dict):
            raise ValueError(f"cassette 缺少 cases：{path}")
        return cls(cases)

    def set_case(self, case_id: str) -> None:
        if case_id not in self.cases:
            raise RuntimeError(f"cassette 缺少用例 {case_id}")
        self._case_id = case_id
        self._index = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def invoke(self, payload, config=None, **kwargs):
        if not self._case_id:
            raise RuntimeError("未选择 cassette 用例")
        sequence = self.cases[self._case_id]
        if self._index >= len(sequence):
            raise RuntimeError(f"cassette 用例 {self._case_id} 响应耗尽")
        item = sequence[self._index]
        self._index += 1
        if not isinstance(item, dict):
            raise RuntimeError(f"cassette 用例 {self._case_id} 含非法响应")
        return _load_ai(item)


class RecordingChatModel:
    """包装真实模型，把 bind_tools/invoke 的 AIMessage 写入 cassette。"""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.cases: dict[str, list[dict]] = {}
        self.turns: list[dict] = []
        self._case_id = ""

    def begin(self, case_id: str) -> None:
        self._case_id = case_id
        self.turns = []

    def end(self) -> None:
        self.cases[self._case_id] = list(self.turns)
        self.turns = []
        self._case_id = ""

    def bind_tools(self, tools, **kwargs):
        return _InvokeRecorder(self.inner.bind_tools(tools, **kwargs), self)

    def invoke(self, payload, config=None, **kwargs):
        message = self.inner.invoke(payload, config=config, **kwargs)
        self.turns.append(_dump_ai(message))
        return message


class _InvokeRecorder:
    def __init__(self, inner, parent: RecordingChatModel) -> None:
        self.inner = inner
        self.parent = parent

    def bind_tools(self, tools, **kwargs):
        return _InvokeRecorder(self.inner.bind_tools(tools, **kwargs), self.parent)

    def invoke(self, payload, config=None, **kwargs):
        message = self.inner.invoke(payload, config=config, **kwargs)
        self.parent.turns.append(_dump_ai(message))
        return message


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
    parser.add_argument(
        "--model-mode",
        choices=["live", "replay"],
        default="live",
        help="live 调真实模型；replay 回放 cassette",
    )
    parser.add_argument("--cassette", default="", help="模型响应 cassette 路径")
    parser.add_argument(
        "--record",
        action="store_true",
        help="本地录制真实模型响应到 --cassette；CI 不要使用",
    )
    args = parser.parse_args(argv)
    if args.repeat < 1:
        print("失败：--repeat 必须 >= 1")
        return 1
    if args.record and args.model_mode == "replay":
        print("失败：--record 不能与 --model-mode replay 同时使用")
        return 1
    if args.record and not args.cassette:
        print("失败：--record 需要 --cassette")
        return 1
    if args.model_mode == "replay" and not args.cassette:
        print("失败：replay 需要 --cassette")
        return 1

    deps = None
    recorder: RecordingChatModel | None = None
    replay: ReplayChatModel | None = None
    try:
        try:
            cases = _load_cases(Path(args.cases))
            settings = load_settings()
            injected = None
            if args.model_mode == "replay":
                replay = ReplayChatModel.from_path(Path(args.cassette))
                injected = replay
            elif args.record:
                recorder = RecordingChatModel(make_model(settings))
                injected = recorder
            try:
                deps = build_deps(settings, model=injected)
            except DatabaseUnavailable as exc:
                print(f"知识库不可用，已跳过 kb_search（{exc}）")
                settings = settings.model_copy(update={"kb_ids": ""})
                deps = build_deps(settings, model=injected)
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
                if replay is not None:
                    try:
                        replay.set_case(case["id"])
                    except RuntimeError as exc:
                        failed += 1
                        total += 1
                        print(f"[FAIL] {label} route=- calls=- ({exc})")
                        continue
                if recorder is not None:
                    recorder.begin(case["id"])
                try:
                    result = _run_case(graph, deps, case["question"])
                    route = str(result.get("semantic_route") or "")
                    calls = _collect_calls(result)
                    ok, detail = _judge(case["expect"], route, calls)
                except Exception as exc:  # noqa: BLE001
                    route = "-"
                    calls = []
                    ok, detail = False, f"{type(exc).__name__}: {exc}"
                if recorder is not None:
                    recorder.end()
                total += 1
                rendered = _format_calls(calls)
                if ok:
                    passed += 1
                    print(f"[PASS] {label} route={route or '-'} calls={rendered}")
                else:
                    failed += 1
                    extra = f" ({detail})" if detail else ""
                    print(f"[FAIL] {label} route={route or '-'} calls={rendered}{extra}")
        if recorder is not None:
            Path(args.cassette).parent.mkdir(parents=True, exist_ok=True)
            Path(args.cassette).write_text(
                json.dumps({"version": 1, "cases": recorder.cases}, ensure_ascii=False, indent=2)
                + "\n",
                encoding="utf-8",
            )
            print(f"已写入 cassette {args.cassette}")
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
