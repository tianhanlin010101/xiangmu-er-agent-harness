"""命令行入口：单次问答或同一会话多轮。

用途：把用户问题送进 react 图，打印回答后再写记忆。
输入：问题文本、--session/--tenant/--store、召回开关。
输出：stdout 上的回答（查过指标时追加口径卡片）；副作用是短期入窗、满 10 轮写长期库。
流程：graph.invoke → 口径卡片 → print → MemoryCurator.after_turn
"""

from __future__ import annotations

import argparse
import logging
import sys
import uuid
from urllib.parse import urlparse

from langchain_core.messages import HumanMessage
from langgraph.errors import GraphRecursionError

from agent_app.answer import append_metric_card
from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.deps import Deps, RunContext
from agent_app.factory import AgentFactory


def main(argv: list[str] | None = None) -> int:
    """用途：程序入口。输入：argv（可空则用 sys.argv）。输出：进程退出码 0/1/2。"""
    _use_utf8_when_piped()
    parser = _parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("agent_app").setLevel(logging.DEBUG if args.verbose else logging.WARNING)

    try:
        settings = load_settings()
        if args.no_memory:
            settings = settings.model_copy(update={"memory_enabled": False})
        deps = build_deps(settings)
    except (RuntimeError, ValueError) as exc:
        print(str(exc))
        return 1

    ctx = RunContext(
        tenant_id=args.tenant,
        store_id=args.store,
        session_id=args.session or uuid.uuid4().hex,
        request_id=uuid.uuid4().hex,
        operator_id=args.operator,
    )
    _print_memory_status(deps, verbose=args.verbose, recall=not args.no_recall)

    if args.show_memory:
        return _show_memory(deps, ctx)

    import agent_app.graph.builder  # noqa: F401

    try:
        graph = AgentFactory.create("react", deps)
    except ValueError as exc:
        print(str(exc))
        return 1

    if args.interactive or not args.question:
        return _repl(graph, deps, ctx, args.verbose, recall=not args.no_recall)
    return _run_question(
        graph, deps, ctx, args.question, args.verbose, recall=not args.no_recall
    )


def _use_utf8_when_piped() -> None:
    """用途：管道输出时改 UTF-8，避免 Windows 乱码。输入/输出：无。"""
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _parser() -> argparse.ArgumentParser:
    """用途：定义 CLI 参数。输入：无。输出：ArgumentParser。"""
    parser = argparse.ArgumentParser(
        prog="python -m agent_app",
        description="单智能体 ReAct。同一 --session 才有多轮窗口记忆。",
    )
    parser.add_argument("question", nargs="?", help="要询问的问题")
    parser.add_argument("--interactive", action="store_true", help="多轮问答，输入 /exit 退出")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="打印节点名（memory_gate、semantic_gate、metric_query、answer、agent、tools）",
    )
    parser.add_argument("--session", default="", help="会话 ID，多轮复用同一 ID")
    parser.add_argument("--tenant", default="demo", help="租户 ID，长期记忆隔离")
    parser.add_argument("--store", default="store-1", help="店铺 ID，长期记忆隔离")
    parser.add_argument("--operator", default="cli", help="操作人 ID")
    parser.add_argument(
        "--no-memory",
        action="store_true",
        help="关闭长期记忆读写（召回 + 每 10 轮更新），短期 10 轮窗口照常",
    )
    parser.add_argument(
        "--no-recall",
        action="store_true",
        help="本次不召回长期记忆（仍会写入）；交互中可用 /off、/on 切换",
    )
    parser.add_argument("--show-memory", action="store_true", help="打印长期记忆和短期窗口快照")
    return parser


def _print_memory_status(deps: Deps, *, verbose: bool, recall: bool = True) -> None:
    """用途：启动时提示记忆是否可用。输入：Deps。输出：一行状态（不打印密码）。"""
    settings = deps.settings
    store = deps.memory.store
    window = f"窗口={settings.window_turns} 轮"
    limit = f"单轮上限={settings.turn_max_chars} 字符"
    recall_text = "召回=开" if recall else "召回=关"
    if not settings.memory_enabled:
        if verbose:
            print(f"记忆：长期=关闭 | {window} | {limit}")
        return
    if store.available:
        if verbose:
            print(
                f"记忆：长期=PG({_dsn_db(settings.postgres_dsn)}) | {window} | "
                f"{limit} | 每 {settings.ltm_update_every} 轮更新 | "
                f"注入上限={settings.mem_inject_tokens} token | {recall_text}"
            )
        return
    reason = getattr(store, "reason", None) or "不可用"
    print(f"记忆：长期=off（{reason}） | {window} | {limit} | {recall_text}")


def _dsn_db(dsn: str) -> str:
    """用途：只显示库名。输入：DSN。输出：path 段，不含账号密码。"""
    name = urlparse(dsn).path.lstrip("/")
    return name or "postgres"


def _show_memory(deps: Deps, ctx: RunContext) -> int:
    """用途：--show-memory。输入：ctx。输出：打印快照，退出码 0。"""
    snap = deps.memory.snapshot(ctx)
    if snap.entries:
        print(f"长期记忆：{len(snap.entries)} 条当前态（店铺共享）")
        block = deps.memory.recall_block(ctx)
        if block:
            print(block)
    else:
        print("长期记忆为空")
    print(f"短期窗口：{len(snap.window_turns)} 轮 / 累计 {snap.total_turns} 轮")
    for turn in snap.window_turns:
        print(f"  第 {turn.index} 轮（{turn.chars} 字符）")
    if not snap.store_available:
        print(f"长期存储不可用：{snap.store_reason}")
    return 0


def _repl(graph, deps, ctx: RunContext, verbose: bool, recall: bool = True) -> int:
    """用途：交互多轮。输入：同一 session。输出：每轮回答；/off /on 只改召回不改写入。"""
    print(f"会话 {ctx.session_id}。输入问题，/exit 退出。")
    print("命令：/off 关闭长期记忆召回，/on 恢复，/exit 退出。")
    while True:
        try:
            question = input("> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        command = question.strip().lower()
        if command == "/exit":
            return 0
        if command == "/off":
            recall = False
            print("已关闭长期记忆召回（本轮起不注入，仍会写入；/on 恢复）")
            continue
        if command == "/on":
            recall = True
            print("已开启长期记忆召回")
            continue
        if command == "/status":
            print(f"召回={'开' if recall else '关'}，窗口={len(deps.memory.history(ctx))} 轮")
            continue
        if not question.strip():
            continue
        ctx = RunContext(
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            session_id=ctx.session_id,
            request_id=uuid.uuid4().hex,
            operator_id=ctx.operator_id,
        )
        _run_question(graph, deps, ctx, question, verbose, recall=recall)
    return 0


def _run_question(
    graph,
    deps: Deps,
    ctx: RunContext,
    question: str,
    verbose: bool,
    recall: bool = True,
) -> int:
    """用途：问一轮并写记忆。输入：问题。输出：打印回答后 after_turn；死循环则退出码 2。"""
    try:
        text, messages = _answer(graph, deps, ctx, question, verbose, recall=recall)
    except GraphRecursionError:
        print(f"已达最大步数 {deps.settings.agent_max_steps}，可能存在工具调用死循环")
        return 2

    shown = (
        append_metric_card(text, messages, semantics=deps.semantics)
        if deps.settings.answer_card_enabled
        else text
    )
    print(shown)
    # 图已经结束，记忆更新放在图外；卡片只用于展示，不写入 messages。
    deps.memory.after_turn(ctx, messages)
    return 0


def _answer(
    graph,
    deps: Deps,
    ctx: RunContext,
    question: str,
    verbose: bool,
    recall: bool = True,
) -> tuple[str, list]:
    """用途：跑图。输入：问题 + memory_recall。输出：(回答文本, 本轮 messages)。"""
    payload = {"messages": [HumanMessage(content=question)], "memory_recall": recall}
    config = {
        "configurable": {"ctx": ctx, "thread_id": ctx.session_id},
        "recursion_limit": deps.settings.agent_max_steps,
    }
    if verbose:
        collected = [payload["messages"][0]]
        last_message = None
        for chunk in graph.stream(payload, config, stream_mode="updates"):
            for node_name, update in chunk.items():
                mode = update.get("memory_mode") if isinstance(update, dict) else None
                print(f"{node_name}({mode})" if mode else node_name)
                messages = update.get("messages") if isinstance(update, dict) else None
                if messages:
                    collected.extend(messages)
                    last_message = messages[-1]
        text = "(模型未返回内容)" if last_message is None else _extract_text(last_message)
        return text, collected

    result = graph.invoke(payload, config)
    messages = list(result["messages"])
    return _extract_text(messages[-1]), messages


def _extract_text(message) -> str:
    """用途：从 AIMessage 取可见正文。输入：一条消息。输出：字符串。"""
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
    """用途：content 可能是 str 或多模态块。输入：content。输出：拼好的纯文本。"""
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
