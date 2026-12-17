"""进程内任务执行：有界线程池、会话锁、租约心跳、清理器、幂等受理。"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from agent_app.api.errors import AppError
from agent_app.api.schemas import request_hash
from agent_app.api.security import Principal
from agent_app.deps import RunContext
from agent_app.tasks.models import Task

logger = logging.getLogger("agent_app.api")

_ACTIVE = ("running", "waiting")


class _RefCountedLockMap:
    """用途：按 key 串行。无人使用时从 map 删掉，避免无限增长。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._items: dict[tuple, tuple[threading.Lock, int]] = {}

    def acquire(self, key: tuple) -> None:
        with self._guard:
            lock, n = self._items.get(key, (threading.Lock(), 0))
            self._items[key] = (lock, n + 1)
        lock.acquire()

    def release(self, key: tuple) -> None:
        lock: threading.Lock | None = None
        with self._guard:
            item = self._items.get(key)
            if item is None:
                return
            lock, n = item
            n -= 1
            if n <= 0:
                self._items.pop(key, None)
            else:
                self._items[key] = (lock, n)
        if lock is not None:
            lock.release()

    @contextmanager
    def hold(self, key: tuple):
        self.acquire(key)
        try:
            yield
        finally:
            self.release(key)


@dataclass
class HeartbeatHandle:
    """用途：一次执行对应的心跳实例。按 token 停止，不按 task_id。"""

    token: str
    task_id: str
    stop: threading.Event
    thread: threading.Thread


class ExecutionService:
    """用途：把 HTTP 提交变成后台 TaskRunner 调用。不解析 API Key。"""

    def __init__(
        self,
        runner,
        task_store,
        *,
        max_concurrency: int,
        shutdown_timeout: float,
        owner_id: str | None = None,
        lease_seconds: float = 30,
        heartbeat_seconds: float = 10,
        reaper_interval_seconds: float = 15,
        waiting_ttl_seconds: float = 900,
        idempotency_ttl_seconds: float = 86400,
        clock=None,
        metrics=None,
        start_reaper: bool = True,
    ) -> None:
        self._runner = runner
        self._store = task_store
        self._shutdown_timeout = shutdown_timeout
        self._lease_seconds = lease_seconds
        self._heartbeat_seconds = heartbeat_seconds
        self._reaper_interval = reaper_interval_seconds
        self._waiting_ttl = waiting_ttl_seconds
        self._idem_ttl = idempotency_ttl_seconds
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._metrics = metrics
        self._owner_id = owner_id or (
            f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self._slots = threading.BoundedSemaphore(max_concurrency)
        self._pool = ThreadPoolExecutor(max_workers=max_concurrency, thread_name_prefix="api-task")
        self._closed = False
        self._close_lock = threading.Lock()
        self._session_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._held: dict[tuple[str, str, str], threading.Lock] = {}
        self._meta = threading.Lock()
        self._futures: set = set()
        self._futures_lock = threading.Lock()
        self._heartbeats: dict[str, HeartbeatHandle] = {}
        self._hb_lock = threading.Lock()
        self._idem_locks = _RefCountedLockMap()
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None
        if start_reaper:
            self.reap_once()
            self._reaper_thread = threading.Thread(
                target=self._reaper_loop, name="api-reaper", daemon=True
            )
            self._reaper_thread.start()

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def submit_chat(
        self,
        principal: Principal,
        request_id: str,
        question: str,
        session_id: str | None,
        idem_key: str,
    ) -> Task:
        self._ensure_open()
        gate = _idem_key(principal, "chat", idem_key)
        with self._idem_locks.hold(gate):
            now = self._clock()
            digest = request_hash({"question": question, "session_id": session_id})
            replay = self._replay(principal, "chat", idem_key, digest, now, request_id)
            if replay is not None:
                return replay
            session = session_id or uuid.uuid4().hex
            ctx = _ctx(principal, request_id, session)
            self._acquire_slot()
            lock = self._acquire_session(ctx)
            submitted = False
            try:
                active = self._active_task(ctx)
                if active is not None:
                    raise AppError(
                        "session_busy",
                        "会话有未完成任务",
                        status_code=409,
                        details={
                            "active_task_id": active.task_id,
                            "active_status": active.status,
                        },
                    )
                task_id = uuid.uuid4().hex
                kind, task = self._store.accept_chat(
                    ctx,
                    operator_id=principal.operator_id,
                    idem_key=idem_key,
                    request_hash=digest,
                    question=question,
                    task_id=task_id,
                    owner=self._owner_id,
                    lease_expires_at=now + timedelta(seconds=self._lease_seconds),
                    idem_expires_at=now + timedelta(seconds=self._idem_ttl),
                    now=now,
                )
                if kind == "conflict":
                    raise AppError("idempotency_conflict", "幂等键与请求内容不一致", status_code=409)
                if kind == "replay":
                    self._idem_metric("replay")
                    if task is None:
                        raise AppError("not_found", "资源不存在", status_code=404)
                    self._log_replay(task, request_id)
                    return task
                if task is None:
                    raise AppError("internal_error", "服务器内部错误", status_code=500)
                self._idem_metric("created")
                try:
                    self._submit(self._run_start, ctx, task.task_id, question, request_id)
                    submitted = True
                except AppError:
                    self._store.mark_failed(ctx, task.task_id, "submit failed")
                    raise
                self._metric_accept()
                logger.info(
                    "event=task_submit task_id=%s request_id=%s status=%s owner=%s",
                    task.task_id,
                    request_id,
                    task.status,
                    self._owner_id,
                )
                return task
            finally:
                if not submitted:
                    self._release(ctx, lock)

    def submit_resume(
        self,
        principal: Principal,
        request_id: str,
        task_id: str,
        choice: str,
        idem_key: str,
    ) -> Task:
        self._ensure_open()
        gate = _idem_key(principal, "resume", idem_key)
        with self._idem_locks.hold(gate):
            now = self._clock()
            digest = request_hash({"task_id": task_id, "choice": choice})
            replay = self._replay(principal, "resume", idem_key, digest, now, request_id)
            if replay is not None:
                return replay
            found = self._store.get_by_task_id(task_id, principal.tenant_id, principal.store_id)
            if found is None:
                raise AppError("not_found", "资源不存在", status_code=404)
            ctx = _ctx(principal, request_id, found.session_id)
            self._acquire_slot()
            lock = self._acquire_session(ctx)
            submitted = False
            try:
                task = self._store.get(ctx, task_id)
                if task is None:
                    raise AppError("not_found", "资源不存在", status_code=404)
                if task.status != "waiting":
                    raise AppError("invalid_task_state", "任务状态不允许该操作", status_code=409)
                others = [
                    item
                    for item in self._store.list(ctx, _ACTIVE)
                    if item.task_id != task_id
                ]
                if others:
                    other = others[0]
                    raise AppError(
                        "session_busy",
                        "会话有未完成任务",
                        status_code=409,
                        details={
                            "active_task_id": other.task_id,
                            "active_status": other.status,
                        },
                    )
                kind, updated = self._store.accept_resume(
                    ctx,
                    operator_id=principal.operator_id,
                    idem_key=idem_key,
                    request_hash=digest,
                    task_id=task_id,
                    owner=self._owner_id,
                    lease_expires_at=now + timedelta(seconds=self._lease_seconds),
                    idem_expires_at=now + timedelta(seconds=self._idem_ttl),
                    now=now,
                )
                if kind == "conflict":
                    raise AppError("idempotency_conflict", "幂等键与请求内容不一致", status_code=409)
                if kind == "rejected":
                    raise AppError("invalid_task_state", "任务状态不允许该操作", status_code=409)
                if kind == "replay":
                    self._idem_metric("replay")
                    if updated is None:
                        raise AppError("not_found", "资源不存在", status_code=404)
                    self._log_replay(updated, request_id)
                    return updated
                if updated is None:
                    raise AppError("internal_error", "服务器内部错误", status_code=500)
                self._idem_metric("created")
                try:
                    self._submit(self._run_resume, ctx, task_id, choice, request_id)
                    submitted = True
                except AppError:
                    self._store.mark_failed(ctx, task_id, "submit failed")
                    raise
                self._metric_accept()
                logger.info(
                    "event=task_submit task_id=%s request_id=%s status=%s owner=%s",
                    updated.task_id,
                    request_id,
                    updated.status,
                    self._owner_id,
                )
                return updated
            finally:
                if not submitted:
                    self._release(ctx, lock)

    def cancel(self, principal: Principal, task_id: str) -> Task:
        self._ensure_open()
        found = self._store.get_by_task_id(task_id, principal.tenant_id, principal.store_id)
        if found is None:
            raise AppError("not_found", "资源不存在", status_code=404)
        ctx = _ctx(principal, uuid.uuid4().hex, found.session_id)
        details = {"active_task_id": found.task_id, "active_status": found.status}
        lock = self._acquire_session(ctx, take_slot=False, busy_details=details)
        try:
            ok = self._runner.cancel_atomic(ctx, task_id)
            if ok:
                updated = self._store.get(ctx, task_id)
                if updated is None:
                    raise AppError("not_found", "资源不存在", status_code=404)
                return updated
            current = self._store.get(ctx, task_id)
            if current is None:
                raise AppError("not_found", "资源不存在", status_code=404)
            raise AppError("invalid_task_state", "任务状态不允许该操作", status_code=409)
        finally:
            self._release(ctx, lock, release_slot=False)

    def get_task(self, principal: Principal, task_id: str) -> Task:
        task = self._store.get_by_task_id(task_id, principal.tenant_id, principal.store_id)
        if task is None:
            raise AppError("not_found", "资源不存在", status_code=404)
        return task

    def list_tasks(
        self,
        principal: Principal,
        session_id: str,
        *,
        statuses: tuple[str, ...] | None = None,
        limit: int = 20,
        cursor: tuple[datetime, str] | None = None,
    ) -> tuple[list[Task], tuple[datetime, str] | None]:
        return self._store.list_page(
            principal.tenant_id,
            principal.store_id,
            session_id,
            statuses=statuses,
            limit=limit,
            cursor=cursor,
        )

    def task_status_counts(self, principal: Principal) -> dict[str, int]:
        return self._store.count_by_status(principal.tenant_id, principal.store_id)

    def reap_once(self) -> tuple[int, int, int]:
        now = self._clock()
        leases = self._store.reap_expired_leases(now)
        waiting = self._store.expire_waiting(now)
        idem = self._store.cleanup_expired_idempotency(now)
        if self._metrics is not None:
            self._metrics.reaper(leases, waiting, idem)
        if leases or waiting or idem:
            logger.info(
                "event=task_reap leases=%s waiting=%s idempotency=%s",
                leases,
                waiting,
                idem,
            )
        return leases, waiting, idem

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        with self._futures_lock:
            pending = [item for item in self._futures if not item.done()]
        if pending:
            wait(pending, timeout=self._shutdown_timeout)
            leftover = sum(1 for item in pending if not item.done())
            if leftover:
                logger.warning("关闭超时，仍有 %d 个任务在执行", leftover)
        self._stop_reaper()
        self._stop_all_heartbeats()
        self._pool.shutdown(wait=False, cancel_futures=False)

    def _replay(
        self,
        principal: Principal,
        endpoint: str,
        idem_key: str,
        digest: str,
        now: datetime,
        request_id: str,
    ) -> Task | None:
        rec = self._store.get_idempotency(
            principal.tenant_id,
            principal.store_id,
            principal.operator_id,
            endpoint,
            idem_key,
            now,
        )
        if rec is None:
            return None
        if rec.request_hash != digest:
            self._idem_metric("conflict")
            raise AppError("idempotency_conflict", "幂等键与请求内容不一致", status_code=409)
        task = self._store.get_by_task_id(rec.task_id, principal.tenant_id, principal.store_id)
        if task is None:
            raise AppError("not_found", "资源不存在", status_code=404)
        self._idem_metric("replay")
        self._log_replay(task, request_id)
        return task

    def _log_replay(self, task: Task, request_id: str) -> None:
        logger.info(
            "event=task_replay task_id=%s request_id=%s status=%s",
            task.task_id,
            request_id,
            task.status,
        )

    def _ensure_open(self) -> None:
        if self._closed:
            raise AppError("service_unavailable", "服务正在关闭", status_code=503)

    def _acquire_slot(self) -> None:
        if not self._slots.acquire(blocking=False):
            raise AppError("too_many_requests", "并发任务已满", status_code=429)

    def _acquire_session(
        self,
        ctx: RunContext,
        *,
        take_slot: bool = True,
        busy_details=None,
    ) -> threading.Lock:
        key = _session_key(ctx)
        with self._meta:
            lock = self._session_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[key] = lock
            got = lock.acquire(blocking=False)
            if got:
                self._held[key] = lock
        if not got:
            if take_slot:
                try:
                    self._slots.release()
                except ValueError:
                    pass
            raise AppError(
                "session_busy",
                "会话有未完成任务",
                status_code=409,
                details=busy_details,
            )
        return lock

    def _release(
        self,
        ctx: RunContext,
        lock: threading.Lock | None = None,
        *,
        release_slot: bool = True,
    ) -> None:
        key = _session_key(ctx)
        with self._meta:
            held = self._held.pop(key, None)
            target = held or lock
            if target is not None:
                try:
                    target.release()
                except RuntimeError:
                    pass
            current = self._session_locks.get(key)
            if current is not None and key not in self._held and not current.locked():
                self._session_locks.pop(key, None)
        if release_slot:
            try:
                self._slots.release()
            except ValueError:
                pass

    def _active_task(self, ctx: RunContext) -> Task | None:
        items = self._store.list(ctx, _ACTIVE)
        return items[0] if items else None

    def _submit(self, fn, *args) -> None:
        try:
            future = self._pool.submit(fn, *args)
        except RuntimeError as exc:
            raise AppError("service_unavailable", "服务正在关闭", status_code=503) from exc
        with self._futures_lock:
            self._futures.add(future)
        future.add_done_callback(self._forget)

    def _forget(self, future) -> None:
        with self._futures_lock:
            self._futures.discard(future)

    def _run_start(
        self, ctx: RunContext, task_id: str, question: str, request_id: str
    ) -> None:
        self._run(
            ctx,
            task_id,
            request_id,
            lambda: self._runner.start_task(
                ctx, task_id, question, waiting_ttl_seconds=self._waiting_ttl
            ),
        )

    def _run_resume(
        self, ctx: RunContext, task_id: str, choice: str, request_id: str
    ) -> None:
        self._run(
            ctx,
            task_id,
            request_id,
            lambda: self._runner.resume_task(
                ctx, task_id, choice, waiting_ttl_seconds=self._waiting_ttl
            ),
        )

    def _run(self, ctx: RunContext, task_id: str, request_id: str, fn) -> None:
        started = time.perf_counter()
        status = "failed"
        handle = self._start_heartbeat(task_id)
        if self._metrics is not None:
            self._metrics.start_execution()
        logger.info(
            "event=task_start task_id=%s request_id=%s status=running owner=%s",
            task_id,
            request_id,
            self._owner_id,
        )
        try:
            outcome = fn()
            status = getattr(outcome, "status", None) or "failed"
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "event=task_failed task_id=%s request_id=%s status=failed error_type=%s",
                task_id,
                request_id,
                type(exc).__name__,
            )
            task = self._store.get(ctx, task_id)
            if task is None or task.status == "running":
                self._store.mark_failed(ctx, task_id, "execution error")
            status = "failed"
        finally:
            elapsed = time.perf_counter() - started
            self._finish_run(ctx, handle, status, elapsed, request_id)

    def _finish_run(
        self,
        ctx: RunContext,
        handle: HeartbeatHandle,
        status: str,
        elapsed: float,
        request_id: str,
    ) -> None:
        if status == "waiting":
            event = "task_waiting"
        elif status == "completed":
            event = "task_completed"
        else:
            event = "task_failed" if status == "failed" else "task_end"
        logger.info(
            "event=%s task_id=%s request_id=%s status=%s duration_ms=%.1f",
            event,
            handle.task_id,
            request_id,
            status,
            elapsed * 1000,
        )
        if self._metrics is not None:
            self._metrics.finish_execution(status, elapsed)
        self._stop_heartbeat(handle)
        self._release(ctx)
        handle.thread.join(timeout=1)

    def _start_heartbeat(self, task_id: str) -> HeartbeatHandle:
        token = uuid.uuid4().hex
        stop = threading.Event()

        def loop() -> None:
            while not stop.wait(self._heartbeat_seconds):
                now = self._clock()
                try:
                    ok = self._store.renew_lease(
                        task_id,
                        self._owner_id,
                        now,
                        now + timedelta(seconds=self._lease_seconds),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "event=task_heartbeat_error task_id=%s error_type=%s",
                        task_id,
                        type(exc).__name__,
                    )
                    if self._metrics is not None:
                        self._metrics.heartbeat_error(type(exc).__name__)
                    continue
                if not ok:
                    logger.warning(
                        "event=task_heartbeat_miss task_id=%s status=running",
                        task_id,
                    )
                    if self._metrics is not None:
                        self._metrics.heartbeat_miss()
                    break

        thread = threading.Thread(
            target=loop, name=f"api-hb-{task_id[:8]}-{token[:6]}", daemon=True
        )
        handle = HeartbeatHandle(token=token, task_id=task_id, stop=stop, thread=thread)
        with self._hb_lock:
            self._heartbeats[token] = handle
        thread.start()
        return handle

    def _stop_heartbeat(self, handle: HeartbeatHandle | None) -> None:
        if handle is None:
            return
        with self._hb_lock:
            item = self._heartbeats.pop(handle.token, None)
        if item is None:
            return
        item.stop.set()

    def _stop_all_heartbeats(self) -> None:
        with self._hb_lock:
            items = list(self._heartbeats.values())
            self._heartbeats.clear()
        for handle in items:
            handle.stop.set()
            handle.thread.join(timeout=1)

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(self._reaper_interval):
            try:
                self.reap_once()
            except Exception as exc:  # noqa: BLE001
                logger.warning("event=task_reap_error error_type=%s", type(exc).__name__)

    def _stop_reaper(self) -> None:
        self._reaper_stop.set()
        if self._reaper_thread is not None:
            self._reaper_thread.join(timeout=1)
            self._reaper_thread = None

    def _idem_metric(self, result: str) -> None:
        if self._metrics is not None:
            self._metrics.idem(result)

    def _metric_accept(self) -> None:
        if self._metrics is not None:
            self._metrics.accept_task()


def _session_key(ctx: RunContext) -> tuple[str, str, str]:
    return (ctx.tenant_id, ctx.store_id, ctx.session_id)


def _idem_key(principal: Principal, endpoint: str, idem_key: str) -> tuple:
    return (
        principal.tenant_id,
        principal.store_id,
        principal.operator_id,
        endpoint,
        idem_key,
    )


def _ctx(principal: Principal, request_id: str, session_id: str) -> RunContext:
    return RunContext(
        tenant_id=principal.tenant_id,
        store_id=principal.store_id,
        session_id=session_id,
        request_id=request_id,
        operator_id=principal.operator_id,
    )
