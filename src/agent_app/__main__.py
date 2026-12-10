"""CLI：电商运营问答。请求级上下文从命令行构造。"""

import argparse
import sys
import time
import uuid

from langchain_core.messages import HumanMessage
from langgraph.errors import GraphRecursionError

from agent_app.config import load_settings
from agent_app.container import build_deps, get_graph
from agent_app.deps import RunContext
from agent_app.guardrails.permissions import permissions_for
from agent_app.obs.logging import log_event
from agent_app.obs.usage import extract_usage


def main(argv: list[str] | None = None) -> int:
    _use_utf8_when_piped()
    parser = _parser()
    args = parser.parse_args(argv)

    try:
        settings = load_settings()
        deps = build_deps(settings)
    except (RuntimeError, ValueError) as exc:
        print(str(exc))
        return 1

    import agent_app.graph.builder  # noqa: F401

    try:
        graph = get_graph(args.agent, deps)
    except ValueError as exc:
        print(str(exc))
        return 1

    ctx = _make_ctx(args)
    if args.interactive or not args.question:
        return _repl(graph, deps, ctx, args.verbose)
    return _run_question(graph, deps, ctx, args.question, args.verbose)


def _make_ctx(args) -> RunContext:
    role = args.role
    return RunContext(
        tenant_id=args.tenant,
        store_id=args.store,
        operator_id=args.operator,
        role=role,
        permissions=permissions_for(role),
        request_id=uuid.uuid4().hex,
        session_id=args.session or uuid.uuid4().hex,
    )


def _use_utf8_when_piped() -> None:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m agent_app",
        description="电商运营智能体。P1 只查询和建议，不执行改价/退款/发券。",
    )
    parser.add_argument("question", nargs="?", help="要询问的问题")
    parser.add_argument("--agent", default="ops", help="ops（默认）或 react")
    parser.add_argument("--tenant", default="demo", help="租户 ID")
    parser.add_argument("--store", default="store-1", help="店铺 ID")
    parser.add_argument("--operator", default="op-1", help="操作人 ID")
    parser.add_argument("--role", default="运营", help="客服 / 运营 / 管理员")
    parser.add_argument("--session", default="", help="会话 ID，多轮复用同一 ID")
    parser.add_argument("--interactive", action="store_true", help="多轮问答，输入 /exit 退出")
    parser.add_argument("--verbose", action="store_true", help="打印节点名与 token 用量")
    return parser


def _repl(graph, deps, ctx: RunContext, verbose: bool) -> int:
    print(f"角色 {ctx.role}，会话 {ctx.session_id}。输入问题，/exit 退出。")
    while True:
        try:
            question = input("> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if question.strip() == "/exit":
            return 0
        if not question.strip():
            continue
        ctx = RunContext(
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            operator_id=ctx.operator_id,
            role=ctx.role,
            permissions=ctx.permissions,
            request_id=uuid.uuid4().hex,
            session_id=ctx.session_id,
            tz=ctx.tz,
        )
        _run_question(graph, deps, ctx, question, verbose)
    return 0


def _run_question(graph, deps, ctx: RunContext, question: str, verbose: bool) -> int:
    try:
        text = _answer(graph, deps, ctx, question, verbose)
    except GraphRecursionError:
        print(f"已达最大步数 {deps.settings.agent_max_steps}，可能存在工具调用死循环")
        return 2
    print(text)
    return 0


def _invoke_config(deps, ctx: RunContext) -> dict:
    return {
        "configurable": {"thread_id": ctx.session_id, "ctx": ctx},
        "recursion_limit": deps.settings.agent_max_steps,
    }


def _answer(graph, deps, ctx: RunContext, question: str, verbose: bool) -> str:
    payload = {"messages": [HumanMessage(content=question)]}
    config = _invoke_config(deps, ctx)
    log_event(
        trace_id=ctx.request_id,
        tenant=ctx.tenant_id,
        node="cli",
        tool=None,
        ok=True,
        session=ctx.session_id,
        role=ctx.role,
    )
    if verbose:
        last_message = None
        started = time.monotonic()
        for chunk in graph.stream(payload, config, stream_mode="updates"):
            for node_name, update in chunk.items():
                elapsed_ms = int((time.monotonic() - started) * 1000)
                print(f"{node_name} {elapsed_ms}ms")
                messages = update.get("messages") if isinstance(update, dict) else None
                if messages:
                    last_message = messages[-1]
                    usage = extract_usage(last_message)
                    if usage:
                        print(
                            f"tokens in={usage['input_tokens']} out={usage['output_tokens']} "
                            f"total={usage['total_tokens']}"
                        )
        if last_message is None:
            return "(模型未返回内容)"
        return _extract_text(last_message)

    result = graph.invoke(payload, config)
    return _extract_text(result["messages"][-1])


def _extract_text(message) -> str:
    content = getattr(message, "content", "")
    text = _content_to_text(content)
    if text:
        return text
    extra = getattr(message, "additional_kwargs", None) or {}
    reasoning = getattr(message, "reasoning_content", None) or extra.get("reasoning_content")
    if reasoning and str(reasoning).strip():
        return str(reasoning).strip()
    return "(模型未返回内容)"


def _content_to_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
        return "".join(parts).strip()
    return str(content).strip()


if __name__ == "__main__":
    raise SystemExit(main())
