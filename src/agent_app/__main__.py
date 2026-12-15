"""命令行入口：单次问答或同一会话多轮。

用途：把用户问题送进 TaskRunner；waiting 可跨进程 --resume。
输入：问题文本、--session/--tenant/--store、召回开关、任务命令。
输出：stdout 上的回答（查过指标时追加口径卡片）；完成才写记忆。
"""

from __future__ import annotations

import argparse
import logging
import sys
import uuid
from urllib.parse import urlparse

from langgraph.errors import GraphRecursionError

from agent_app.answer import append_metric_card
from agent_app.config import load_settings
from agent_app.container import build_deps
from agent_app.deps import Deps, RunContext
from agent_app.factory import AgentFactory
from agent_app.tasks.runner import TaskOutcome, TaskRunner, interrupt_payload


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

    deps = None
    try:
        settings = load_settings()
        if args.no_memory:
            settings = settings.model_copy(update={"memory_enabled": False})
        if args.no_interrupt:
            settings = settings.model_copy(update={"interrupt_enabled": False})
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
    try:
        return _run(deps, ctx, args)
    finally:
        if deps is not None:
            if deps.mcp_host is not None:
                deps.mcp_host.close()
            if deps.checkpointer is not None:
                deps.checkpointer.close()


def _run(deps: Deps, ctx: RunContext, args) -> int:
    if deps.task_store is not None and deps.task_store.available:
        deps.task_store.reconcile_running(ctx)
    _print_memory_status(deps, verbose=args.verbose, recall=not args.no_recall)

    if args.show_memory:
        return _show_memory(deps, ctx)
    if args.list_tasks:
        return _list_tasks(deps, ctx)
    if args.cancel:
        return _cancel_task(deps, ctx, args.cancel)

    import agent_app.graph.builder  # noqa: F401

    try:
        graph = AgentFactory.create("react", deps)
    except ValueError as exc:
        print(str(exc))
        return 1

    runner = TaskRunner(graph, deps)
    if args.resume:
        return _resume_cli(runner, deps, ctx, args)
    if args.interactive or not args.question:
        return _repl(runner, deps, ctx, args)
    return _run_question(runner, deps, ctx, args.question, args)


def _use_utf8_when_piped() -> None:
    """用途：管道输出时改 UTF-8，避免 Windows 乱码。输入/输出：无。"""
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _parser() -> argparse.ArgumentParser:
    """用途：定义 CLI 参数。输入：无。输出：ArgumentParser。"""
    parser = argparse.ArgumentParser(
        prog="python -m agent_app",
        description="单智能体 ReAct。关机后接着聊必须传同一 --session。",
    )
    parser.add_argument("question", nargs="?", help="要询问的问题")
    parser.add_argument("--interactive", action="store_true", help="多轮问答，输入 /exit 退出")
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="打印记忆状态与 task_id",
    )
    parser.add_argument(
        "--session",
        default="",
        help="会话 ID；多轮和关机后续聊必须复用同一 ID（不传则仅当前进程有效）",
    )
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
        help="本次不注入短期窗口和长期记忆（仍会写入）；交互中可用 /off、/on 切换",
    )
    parser.add_argument("--show-memory", action="store_true", help="打印长期记忆和短期窗口快照")
    parser.add_argument(
        "--no-interrupt",
        action="store_true",
        help="关闭多口径暂停；退回列候选后结束",
    )
    parser.add_argument(
        "--list-tasks",
        action="store_true",
        help="列出当前会话 waiting/running 任务",
    )
    parser.add_argument("--resume", default="", metavar="TASK_ID", help="恢复 waiting 任务")
    parser.add_argument("--cancel", default="", metavar="TASK_ID", help="取消 waiting 任务")
    parser.add_argument("--choice", default="", help="非交互恢复时的选择，例如 1")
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


def _list_tasks(deps: Deps, ctx: RunContext) -> int:
    """用途：--list-tasks。输入：当前会话。输出：waiting/running 列表。"""
    if deps.task_store is None:
        print("任务表不可用")
        return 1
    tasks = deps.task_store.list(ctx, ("waiting", "running"))
    if not tasks:
        print("没有 waiting / running 任务")
        return 0
    for task in tasks:
        print(f"{task.status}\t{task.task_id}\t{task.question}")
    return 0


def _cancel_task(deps: Deps, ctx: RunContext, task_id: str) -> int:
    import agent_app.graph.builder  # noqa: F401

    try:
        graph = AgentFactory.create("react", deps)
        TaskRunner(graph, deps).cancel(ctx, task_id)
    except (RuntimeError, ValueError) as exc:
        print(str(exc))
        return 1
    print(f"已取消 {task_id}")
    return 0


def _repl(runner: TaskRunner, deps: Deps, ctx: RunContext, args) -> int:
    """用途：交互多轮。输入：同一 session。输出：每轮回答；/off /on 只改召回不改写入。"""
    recall = not args.no_recall
    print(f"会话 {ctx.session_id}。输入问题，/exit 退出。")
    print("命令：/off /on /status /tasks /resume <id> /cancel <id> /exit")
    while True:
        try:
            question = input("> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        command = question.strip()
        lowered = command.lower()
        if lowered == "/exit":
            return 0
        if lowered == "/off":
            recall = False
            print("已关闭短期+长期召回（本轮起不注入，仍会写入；/on 恢复）")
            continue
        if lowered == "/on":
            recall = True
            print("已开启短期+长期召回")
            continue
        if lowered == "/status":
            print(f"召回={'开' if recall else '关'}，窗口={len(deps.memory.history(ctx))} 轮")
            continue
        if lowered == "/tasks":
            _list_tasks(deps, ctx)
            continue
        if lowered.startswith("/resume"):
            parts = command.split()
            if len(parts) < 2:
                print("用法：/resume <task_id> [选择]")
                continue
            choice = parts[2] if len(parts) > 2 else ""
            fake = argparse.Namespace(choice=choice, verbose=args.verbose, no_recall=not recall)
            _resume_cli(runner, deps, ctx, fake, task_id=parts[1], prompt=True)
            continue
        if lowered.startswith("/cancel"):
            parts = command.split()
            if len(parts) < 2:
                print("用法：/cancel <task_id>")
                continue
            _cancel_task(deps, ctx, parts[1])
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
        args.no_recall = not recall
        _run_question(runner, deps, ctx, question, args)
    return 0


def _run_question(runner: TaskRunner, deps: Deps, ctx: RunContext, question: str, args) -> int:
    """用途：问一轮。waiting 时 TTY 可接着选；管道则保持等待退出 0。"""
    try:
        outcome = runner.start(ctx, question, recall=not args.no_recall)
    except GraphRecursionError:
        print(f"已达最大步数 {deps.settings.agent_max_steps}，可能存在工具调用死循环")
        return 2
    except RuntimeError as exc:
        print(str(exc))
        return 1
    return _finish_outcome(
        runner, deps, ctx, outcome, args, prompt=sys.stdin.isatty(), consume_choice=True
    )


def _resume_cli(
    runner: TaskRunner,
    deps: Deps,
    ctx: RunContext,
    args,
    *,
    task_id: str = "",
    prompt: bool | None = None,
) -> int:
    task_id = task_id or args.resume
    task = deps.task_store.get(ctx, task_id) if deps.task_store is not None else None
    if task is None or task.status != "waiting":
        print("任务不存在或不在等待状态")
        return 1
    _print_waiting_task(task)
    choice = (getattr(args, "choice", "") or "").strip()
    allow_prompt = sys.stdin.isatty() if prompt is None else prompt
    if not choice:
        if not allow_prompt:
            print(f"已保持等待 task_id={task_id}")
            return 0
        try:
            choice = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            print(f"已保持等待 task_id={task_id}")
            return 0
        if not choice:
            print(f"已保持等待 task_id={task_id}")
            return 0
    try:
        outcome = runner.resume(ctx, task_id, choice)
    except GraphRecursionError:
        print(f"已达最大步数 {deps.settings.agent_max_steps}，可能存在工具调用死循环")
        return 2
    except RuntimeError as exc:
        print(str(exc))
        return 1
    return _finish_outcome(
        runner, deps, ctx, outcome, args, prompt=allow_prompt, consume_choice=False
    )


def _finish_outcome(
    runner: TaskRunner,
    deps: Deps,
    ctx: RunContext,
    outcome: TaskOutcome,
    args,
    *,
    prompt: bool,
    consume_choice: bool = True,
) -> int:
    first_choice = (getattr(args, "choice", "") or "").strip() if consume_choice else ""
    while outcome.status == "waiting":
        _print_interrupt(outcome)
        selected = first_choice
        first_choice = ""
        if not selected:
            if not prompt:
                print(f"已保持等待 task_id={outcome.task_id}")
                return 0
            try:
                selected = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                print(f"已保持等待 task_id={outcome.task_id}")
                return 0
            if not selected:
                print(f"已保持等待 task_id={outcome.task_id}")
                return 0
        try:
            outcome = runner.resume(ctx, outcome.task_id, selected)
        except GraphRecursionError:
            print(f"已达最大步数 {deps.settings.agent_max_steps}，可能存在工具调用死循环")
            return 2
        except RuntimeError as exc:
            print(str(exc))
            return 1
    return _print_completed(deps, outcome, verbose=getattr(args, "verbose", False))


def _print_completed(deps: Deps, outcome: TaskOutcome, *, verbose: bool) -> int:
    if outcome.status != "completed":
        if outcome.text:
            print(outcome.text)
        else:
            print(f"任务 {outcome.status}：{outcome.task_id}")
        return 0
    shown = (
        append_metric_card(outcome.text, outcome.messages, semantics=deps.semantics)
        if deps.settings.answer_card_enabled
        else outcome.text
    )
    if verbose:
        print(f"task_id={outcome.task_id}")
    print(shown)
    return 0


def _print_interrupt(outcome: TaskOutcome) -> None:
    payload = interrupt_payload(outcome.interrupt) if outcome.interrupt is not None else {}
    if not isinstance(payload, dict):
        print(payload)
        print(f"task_id={outcome.task_id}")
        return
    print(payload.get("question") or "请选择一个口径：")
    for option in payload.get("options") or []:
        print(
            f"  {option.get('index')}. {option.get('name')}"
            f"（{option.get('metric_id')}）：{option.get('difference')}"
        )
    print(f"task_id={outcome.task_id}")


def _print_waiting_task(task) -> None:
    payload = task.interrupt_payload or {}
    print(payload.get("question") or "请选择一个口径：")
    for option in payload.get("options") or []:
        print(
            f"  {option.get('index')}. {option.get('name')}"
            f"（{option.get('metric_id')}）：{option.get('difference')}"
        )
    print(f"task_id={task.task_id}")


if __name__ == "__main__":
    raise SystemExit(main())
