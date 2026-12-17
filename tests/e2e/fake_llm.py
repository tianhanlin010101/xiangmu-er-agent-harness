"""本地 OpenAI 兼容假 LLM。用 Event 阻塞下一次调用，不引入新依赖。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_BODY = {
    "id": "chatcmpl-e2e",
    "object": "chat.completion",
    "created": 0,
    "model": "deepseek-flash",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "E2E_STUB_OK"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class FakeLlmServer(ThreadingHTTPServer):
    """用途：拦截 Chat Completions。输入：hold_next/release。输出：OpenAI JSON。"""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.request_count = 0
        self._count_lock = threading.Lock()
        self._held = threading.Event()
        self._release = threading.Event()
        self._release.set()
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> None:
        self._thread = threading.Thread(target=self.serve_forever, name="e2e-llm", daemon=True)
        self._thread.start()

    def hold_next(self) -> None:
        self._held.clear()
        self._release.clear()

    def wait_active(self, timeout: float = 10.0) -> bool:
        return self._held.wait(timeout)

    def release(self) -> None:
        self._release.set()

    def note_request(self) -> None:
        with self._count_lock:
            self.request_count += 1

    def wait_if_held(self) -> None:
        if self._release.is_set():
            return
        self._held.set()
        self._release.wait(timeout=60)

    def close(self) -> None:
        self.release()
        self.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        self.server_close()


class _Handler(BaseHTTPRequestHandler):
    server: FakeLlmServer

    def log_message(self, format: str, *args) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        path = self.path.split("?", 1)[0].rstrip("/")
        if path != "/v1/chat/completions":
            self._write(404, b"{}")
            return
        self.server.note_request()
        self.server.wait_if_held()
        payload = json.dumps(_BODY, ensure_ascii=False).encode("utf-8")
        self._write(200, payload)

    def _write(self, status: int, body: bytes) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return
