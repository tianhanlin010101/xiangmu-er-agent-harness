"""用真实模型验证技能调用。手动脚本，不接入生产、不写库。"""

from __future__ import annotations

import argparse
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.knowledge.exceptions import DatabaseUnavailable


def _use_utf8_when_piped() -> None:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _preview(text: str, limit: int = 120) -> str:
    return (text or "").replace("\n", " ").strip()[:limit]


def main(argv: list[str] | None = None) -> int:
    _use_utf8_when_piped()
    parser = argparse.ArgumentParser(description="用真实模型验证技能")
    parser.add_argument("question")
    args = parser.parse_args(argv)
    settings = load_settings()
    deps = None
    try:
        try:
            deps = build_deps(settings)
        except DatabaseUnavailable as exc:
            print(f"知识库不可用，已跳过 kb_search（{exc}）")
            settings = settings.model_copy(update={"kb_ids": ""})
            deps = build_deps(settings)
        graph = build_react(deps)
        ctx = RunContext(
            tenant_id="demo",
            store_id="store-1",
            session_id=uuid.uuid4().hex,
            request_id=uuid.uuid4().hex,
        )
        result = graph.invoke(
            {"messages": [HumanMessage(content=args.question)], "memory_recall": False},
            {
                "configurable": {"ctx": ctx, "thread_id": ctx.session_id},
                "recursion_limit": settings.agent_max_steps,
            },
        )
        print(f"semantic_route: {result.get('semantic_route')}")
        for message in result.get("messages") or []:
            if isinstance(message, AIMessage):
                calls = getattr(message, "tool_calls", None) or []
                if calls:
                    for call in calls:
                        print(f"AI tool_call: {call.get('name')} {call.get('args')}")
                elif message.content:
                    print(f"AI: {_preview(str(message.content), 240)}")
            elif isinstance(message, ToolMessage):
                print(f"Tool {message.name}: {_preview(str(message.content))}")
        last = (result.get("messages") or [])[-1]
        print(f"最终回答: {getattr(last, 'content', last)}")
        return 0
    finally:
        if deps is not None and deps.mcp_host is not None:
            deps.mcp_host.close()


if __name__ == "__main__":
    raise SystemExit(main())
