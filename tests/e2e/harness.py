"""启动/强杀/重启真实 uvicorn，并做 HTTP 与数据库故障注入。"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
LOG_CONFIG = ROOT / "deploy" / "uvicorn-logging.json"
API_KEY = "e2e-api-key"
READY_TIMEOUT = 30.0


@dataclass
class HttpResult:
    status_code: int
    body: dict | list | None
    headers: dict[str, str]
    request_id: str
    text: str


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ApiHarness:
    """用途：真实 API 子进程。输入：测试 DSN、假 LLM、日志文件。"""

    def __init__(self, dsn: str, stub_base_url: str, log_path: Path) -> None:
        self.dsn = dsn
        self.stub_base_url = stub_base_url
        self.log_path = log_path
        self.port = 0
        self.base_url = ""
        self._proc: subprocess.Popen | None = None
        self._log_handle = None

    @property
    def headers(self) -> dict[str, str]:
        return {"X-API-Key": API_KEY}

    def start(self) -> None:
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        env = os.environ.copy()
        env.update(
            {
                "APP_ENV": "prod",
                "TASK_STORE": "postgres",
                "CHECKPOINTER": "postgres",
                "POSTGRES_DSN": self.dsn,
                "CHECKPOINT_DSN": self.dsn,
                "API_KEY": API_KEY,
                "API_TENANT_ID": "demo",
                "API_STORE_ID": "store-1",
                "API_OPERATOR_ID": "e2e",
                "API_MAX_CONCURRENCY": "1",
                "TASK_LEASE_SECONDS": "6",
                "TASK_HEARTBEAT_SECONDS": "2",
                "TASK_REAPER_INTERVAL_SECONDS": "1",
                "TASK_WAITING_TTL_SECONDS": "300",
                "TASK_IDEMPOTENCY_TTL_SECONDS": "3600",
                "LLM_PROVIDER": "deepseek",
                "LLM_MODEL": "deepseek-flash",
                "LLM_BASE_URL": self.stub_base_url,
                "LLM_API_KEY": "e2e-stub-key",
                "LLM_TIMEOUT": "30",
                "LLM_MAX_RETRIES": "0",
                "SEMANTIC_ENABLED": "true",
                "INTERRUPT_ENABLED": "true",
                "SEMANTIC_DIR": "",
                "MCP_CONFIG": "",
                "EMBEDDING_ENABLED": "false",
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_handle = open(self.log_path, "a", encoding="utf-8")
        self._proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "agent_app.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(self.port),
                "--log-config",
                str(LOG_CONFIG),
            ],
            cwd=str(ROOT),
            env=env,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
        )
        try:
            self._wait_ready()
        except Exception:
            self.kill()
            raise

    def kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.wait(timeout=5)
        if self._log_handle is not None:
            self._log_handle.flush()
            self._log_handle.close()
            self._log_handle = None

    def restart(self) -> None:
        self.kill()
        self.start()

    def close(self) -> None:
        self.kill()

    def chat(self, question: str, session_id: str, idem_key: str) -> HttpResult:
        return self._request(
            "POST",
            "/v1/chat",
            json={"question": question, "session_id": session_id},
            idem_key=idem_key,
        )

    def resume(self, task_id: str, choice: str, idem_key: str) -> HttpResult:
        return self._request(
            "POST",
            f"/v1/tasks/{task_id}/resume",
            json={"choice": choice},
            idem_key=idem_key,
        )

    def get_task(self, task_id: str) -> HttpResult:
        return self._request("GET", f"/v1/tasks/{task_id}")

    def list_tasks(self, session_id: str) -> HttpResult:
        return self._request("GET", "/v1/tasks", params={"session_id": session_id})

    def wait_task(self, task_id: str, expected: str, timeout: float = 20.0) -> dict:
        deadline = threading.Event()
        last = None
        elapsed = 0.0
        step = 0.2
        while elapsed < timeout:
            result = self.get_task(task_id)
            if result.status_code == 200 and isinstance(result.body, dict):
                last = result.body
                if last.get("status") == expected:
                    return last
            deadline.wait(step)
            elapsed += step
        raise AssertionError(
            f"任务 {task_id} 在 {timeout}s 内未到 {expected}，最后={last}。日志尾部：\n{self.log_tail()}"
        )

    def task_row(self, task_id: str) -> dict | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as conn:
            return conn.execute(
                "SELECT * FROM agent_task WHERE task_id = %s",
                (task_id,),
            ).fetchone()

    def terminate_other_backends(self) -> int:
        with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
            rows = conn.execute(
                """
                SELECT pid FROM pg_stat_activity
                WHERE datname = current_database()
                  AND pid <> pg_backend_pid()
                """
            ).fetchall()
            killed = 0
            for row in rows:
                conn.execute("SELECT pg_terminate_backend(%s)", (row["pid"],))
                killed += 1
            return killed

    def log_text(self) -> str:
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def log_tail(self, lines: int = 80) -> str:
        text = self.log_text().splitlines()
        return "\n".join(text[-lines:])

    def _wait_ready(self) -> None:
        deadline = threading.Event()
        elapsed = 0.0
        step = 0.2
        last_error = ""
        while elapsed < READY_TIMEOUT:
            proc = self._proc
            if proc is not None and proc.poll() is not None:
                raise RuntimeError(
                    f"API 进程启动失败 exit={proc.returncode}。日志尾部：\n{self.log_tail()}"
                )
            try:
                health = httpx.get(f"{self.base_url}/healthz", timeout=2.0)
                ready = httpx.get(f"{self.base_url}/readyz", timeout=2.0)
                if health.status_code == 200 and ready.status_code == 200:
                    return
                last_error = f"healthz={health.status_code} readyz={ready.status_code}"
            except httpx.HTTPError as exc:
                last_error = str(exc)
            deadline.wait(step)
            elapsed += step
        raise RuntimeError(f"API 未就绪：{last_error}。日志尾部：\n{self.log_tail()}")

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
        params: dict | None = None,
        idem_key: str | None = None,
    ) -> HttpResult:
        headers = dict(self.headers)
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        response = httpx.request(
            method,
            f"{self.base_url}{path}",
            json=json,
            params=params,
            headers=headers,
            timeout=15.0,
        )
        parsed = None
        if response.content:
            try:
                parsed = response.json()
            except ValueError:
                parsed = None
        request_id = response.headers.get("x-request-id") or response.headers.get(
            "X-Request-Id"
        ) or ""
        return HttpResult(
            status_code=response.status_code,
            body=parsed,
            headers=dict(response.headers),
            request_id=request_id,
            text=response.text,
        )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
