"""把一次提问当成任务：start / resume / cancel，完成才写记忆。

用途：thread_id = task_id；waiting 不 after_turn。
输入：编译好的图 + Deps。输出：TaskOutcome。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from agent_app.deps import Deps, RunContext

_LOG = logging.getLogger("agent_app.tasks")


@dataclass
class TaskOutcome:
    """用途：一次 start/resume 的结果。"""

    task_id: str
    status: str
    text: str
    messages: list = field(default_factory=list)
    interrupt: object | None = None


class TaskRunner:
    """用途：编排 agent_task + 图 invoke + 记忆写入。"""

    def __init__(self, graph, deps: Deps) -> None:
        if deps.task_store is None:
            raise RuntimeError("缺少 task_store")
        self.graph = graph
        self.deps = deps
        self.task_store = deps.task_store

    def start(
        self,
        ctx: RunContext,
        question: str,
        recall: bool = True,
        waiting_ttl_seconds: float | None = None,
    ) -> TaskOutcome:
        task_id = uuid.uuid4().hex
        self.task_store.create(ctx, task_id, question)
        return self.start_task(
            ctx, task_id, question, recall=recall, waiting_ttl_seconds=waiting_ttl_seconds
        )

    def start_task(
        self,
        ctx: RunContext,
        task_id: str,
        question: str,
        recall: bool = True,
        waiting_ttl_seconds: float | None = None,
    ) -> TaskOutcome:
        """用途：任务已是 running 时执行图。输入：已有 task_id。输出：TaskOutcome。"""
        payload = {"messages": [HumanMessage(content=question)], "memory_recall": recall}
        try:
            result = self.graph.invoke(payload, self._config(ctx, task_id))
        except Exception as exc:
            self.task_store.mark_failed(ctx, task_id, str(exc))
            raise
        return self._after_invoke(
            ctx, task_id, result, waiting_ttl_seconds=waiting_ttl_seconds
        )

    def resume(
        self,
        ctx: RunContext,
        task_id: str,
        choice: str | None,
        waiting_ttl_seconds: float | None = None,
    ) -> TaskOutcome:
        task = self.task_store.get(ctx, task_id)
        if task is None or task.status != "waiting":
            raise RuntimeError("任务不存在或不在等待状态")
        if not self.task_store.claim_waiting(ctx, task_id):
            raise RuntimeError("任务已被恢复或取消")
        return self.resume_task(
            ctx, task_id, choice, waiting_ttl_seconds=waiting_ttl_seconds
        )

    def resume_task(
        self,
        ctx: RunContext,
        task_id: str,
        choice: str | None,
        waiting_ttl_seconds: float | None = None,
    ) -> TaskOutcome:
        """用途：任务已被 claim 为 running 时继续执行。输入：task_id 与选择。输出：TaskOutcome。"""
        try:
            result = self.graph.invoke(Command(resume=choice), self._config(ctx, task_id))
        except Exception as exc:
            self.task_store.mark_failed(ctx, task_id, str(exc))
            raise
        return self._after_invoke(
            ctx, task_id, result, waiting_ttl_seconds=waiting_ttl_seconds
        )

    def cancel_atomic(self, ctx: RunContext, task_id: str) -> bool:
        """用途：以 store 条件更新为唯一依据取消 waiting。成功才删 checkpoint。"""
        ok = self.task_store.mark_cancelled(ctx, task_id)
        if ok:
            self._delete_thread(task_id)
        return ok

    def cancel(self, ctx: RunContext, task_id: str) -> None:
        if self.cancel_atomic(ctx, task_id):
            return
        task = self.task_store.get(ctx, task_id)
        if task is None:
            raise RuntimeError("任务不存在")
        raise RuntimeError("只支持取消 waiting 任务")

    def _after_invoke(
        self,
        ctx: RunContext,
        task_id: str,
        result,
        waiting_ttl_seconds: float | None = None,
    ) -> TaskOutcome:
        if isinstance(result, dict) and result.get("__interrupt__"):
            payload = interrupt_payload(result["__interrupt__"])
            expires = None
            if waiting_ttl_seconds and waiting_ttl_seconds > 0:
                expires = datetime.now(timezone.utc) + timedelta(seconds=waiting_ttl_seconds)
            ok = self.task_store.mark_waiting(
                ctx, task_id, _jsonable(payload), waiting_expires_at=expires
            )
            status = "waiting"
            if not ok:
                current = self.task_store.get(ctx, task_id)
                status = current.status if current is not None else "failed"
            return TaskOutcome(
                task_id=task_id,
                status=status,
                text="",
                messages=list(result.get("messages") or []),
                interrupt=result["__interrupt__"] if ok else None,
            )
        messages = list(result["messages"]) if isinstance(result, dict) else []
        return self._finalize(ctx, task_id, messages)

    def _finalize(self, ctx: RunContext, task_id: str, messages: list) -> TaskOutcome:
        current = self.task_store.get(ctx, task_id)
        if current is None or current.status != "running":
            return TaskOutcome(
                task_id=task_id,
                status=current.status if current is not None else "failed",
                text="",
                messages=messages,
            )
        text = extract_text(messages[-1]) if messages else ""
        turn = self.deps.memory.after_turn(ctx, messages)
        if (
            turn is None
            and self.deps.memory.short_store.available
            and any(isinstance(item, HumanMessage) for item in messages)
        ):
            _LOG.warning("本轮短期记忆未持久化 task_id=%s", task_id)
        if not self.task_store.mark_completed(ctx, task_id, text):
            lost = self.task_store.get(ctx, task_id)
            return TaskOutcome(
                task_id=task_id,
                status=lost.status if lost is not None else "failed",
                text=text,
                messages=messages,
            )
        self._delete_thread(task_id)
        return TaskOutcome(task_id=task_id, status="completed", text=text, messages=messages)

    def _config(self, ctx: RunContext, task_id: str) -> dict:
        return {
            "configurable": {"ctx": ctx, "thread_id": task_id},
            "recursion_limit": self.deps.settings.agent_max_steps,
        }

    def _delete_thread(self, thread_id: str) -> None:
        runtime = self.deps.checkpointer
        if runtime is None:
            return
        delete = getattr(runtime.saver, "delete_thread", None)
        if not callable(delete):
            return
        try:
            delete(thread_id)
        except Exception:  # noqa: BLE001
            return


def interrupt_payload(interrupts):
    """用途：从 LangGraph __interrupt__ 取出 value。"""
    item = interrupts[0] if isinstance(interrupts, (list, tuple)) and interrupts else interrupts
    return getattr(item, "value", item)


def extract_text(message) -> str:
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


def _jsonable(payload):
    if isinstance(payload, dict):
        return payload
    return {"value": str(payload)}
