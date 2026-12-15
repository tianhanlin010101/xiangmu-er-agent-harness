"""把 MCP 配置文件里的多个远程服务发现成 LangChain 工具。每 server 一个常驻 Client。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx2
from langchain_core.tools import BaseTool, StructuredTool
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field, create_model

logger = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 8000
_DISCOVERY_ATTEMPTS = 3
_DISCOVERY_RETRY_DELAYS = (0.5, 1.0)
_DISCOVERY_BUDGET_SECONDS = 20.0
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_-]")
_ENV_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_JSON_TYPES = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


@dataclass(frozen=True)
class McpServer:
    name: str
    url: str
    headers: dict[str, str]
    tools: tuple[str, ...] = ()


def _sanitize(name: str) -> str:
    return _SAFE_NAME.sub("_", name)


def _expand_placeholders(raw: str, env: Mapping[str, str]) -> tuple[str | None, tuple[str, ...]]:
    missing: list[str] = []

    def replacer(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in env:
            missing.append(key)
            return ""
        return env[key]

    expanded = _ENV_PLACEHOLDER.sub(replacer, raw)
    if missing:
        return None, tuple(missing)
    return expanded, ()


def _headers_from_config(name: str, raw: object, env: Mapping[str, str]) -> dict[str, str] | None:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in raw.items()):
        logger.warning("MCP server %s 跳过：headers 必须是字符串字典", name)
        return None
    headers: dict[str, str] = {}
    for key, value in raw.items():
        expanded, missing = _expand_placeholders(value, env)
        if missing:
            logger.warning("MCP server %s 跳过：环境变量 %s 未设置", name, ", ".join(missing))
            return None
        assert expanded is not None
        headers[key] = expanded
    return headers


def _tools_from_config(name: str, raw: object) -> tuple[str, ...] | None:
    if raw is None:
        logger.warning("MCP server %s 未配置 tools，不暴露工具", name)
        return ()
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        logger.warning("MCP server %s 跳过：tools 必须是字符串数组", name)
        return None
    names = tuple(item.strip() for item in raw)
    if any(not item for item in names):
        logger.warning("MCP server %s 跳过：tools 不能包含空字符串", name)
        return None
    if not names:
        logger.warning("MCP server %s 未配置 tools，不暴露工具", name)
    return names


def load_mcp_servers(path: Path | None, env: Mapping[str, str]) -> tuple[McpServer, ...]:
    """用途：读 JSON 配置。输入：路径与环境映射。输出：合法的 McpServer 元组。"""
    if path is None:
        return ()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning("MCP 配置不存在，已跳过：%s", path)
        return ()
    except OSError:
        logger.warning("MCP 配置不可读，已跳过：%s", path)
        return ()
    except json.JSONDecodeError:
        logger.warning("MCP 配置 JSON 非法，已跳过：%s", path)
        return ()
    servers = payload.get("servers") if isinstance(payload, dict) else None
    if not isinstance(servers, dict):
        logger.warning("MCP 配置根必须是 {\"servers\": {...}}，已跳过：%s", path)
        return ()

    loaded: list[McpServer] = []
    for raw_name, spec in servers.items():
        name = str(raw_name).strip()
        if not name:
            logger.warning("MCP server 跳过：名称为空")
            continue
        if not isinstance(spec, dict):
            logger.warning("MCP server %s 跳过：配置必须是对象", name)
            continue
        url = spec.get("url")
        if not isinstance(url, str) or not url.strip() or not (
            url.startswith("http://") or url.startswith("https://")
        ):
            logger.warning("MCP server %s 跳过：url 非法", name)
            continue
        headers = _headers_from_config(name, spec.get("headers"), env)
        if headers is None:
            continue
        tools = _tools_from_config(name, spec.get("tools") if "tools" in spec else None)
        if tools is None:
            continue
        loaded.append(McpServer(name=name, url=url.strip(), headers=headers, tools=tools))
    return tuple(loaded)


@asynccontextmanager
async def _open_client(server: McpServer):
    async with httpx2.AsyncClient(
        headers=server.headers,
        timeout=httpx2.Timeout(30.0, read=300.0),
    ) as http_client:
        transport = streamable_http_client(server.url, http_client=http_client)
        async with Client(transport) as client:
            yield client


async def _connect_and_discover(server: McpServer, timeout: float):
    """用途：在同一超时内建连并发现工具。成功时调用方持有 stack，直到会话结束再关。"""
    stack = AsyncExitStack()
    try:
        async with asyncio.timeout(timeout):
            client = await stack.enter_async_context(_open_client(server))
            specs = await _list_all_tools(client)
        return stack, client, specs
    except BaseException:
        await stack.aclose()
        raise


async def _list_all_tools(client) -> list:
    """用途：在已打开的 Client 上跟完 tools/list 分页。"""
    tools: list = []
    cursor = None
    seen: set[str] = set()
    while True:
        result = await client.list_tools(cursor=cursor)
        tools.extend(result.tools)
        cursor = getattr(result, "next_cursor", None)
        if not cursor:
            return tools
        if cursor in seen:
            logger.warning("MCP 分页 cursor 重复，停止发现")
            return tools
        seen.add(cursor)


def _result_to_text(result) -> str:
    """用途：把 MCP 调用结果收成一段文本。输入：CallToolResult 或同类对象。输出：截断后的字符串。"""
    parts: list[str] = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text is None and isinstance(block, dict):
            text = block.get("text")
        if text:
            parts.append(str(text))
    if parts:
        text = "".join(parts)
    else:
        structured = getattr(result, "structured_content", None)
        text = str(structured) if structured is not None else str(result)
    text = text.strip()
    if len(text) > _MAX_RESULT_CHARS:
        return text[:_MAX_RESULT_CHARS] + "…（结果过长已截断）"
    return text


def _json_to_python(spec: object) -> type:
    if not isinstance(spec, dict) or "anyOf" in spec or "oneOf" in spec:
        return Any
    raw = spec.get("type")
    if not isinstance(raw, str):
        return Any
    return _JSON_TYPES.get(raw, Any)


def _args_schema(server: McpServer, spec) -> type[BaseModel]:
    schema = getattr(spec, "input_schema", None) or {}
    properties = schema.get("properties") if isinstance(schema, dict) else None
    model_name = "McpArgs_" + _sanitize(f"{server.name}_{getattr(spec, 'name', 'tool') or 'tool'}")
    if not properties:
        return create_model(model_name)
    required = set(schema.get("required") or [])
    fields: dict[str, Any] = {}
    for name, raw in properties.items():
        annotation = _json_to_python(raw)
        description = raw.get("description") if isinstance(raw, dict) else None
        if name in required:
            fields[name] = (annotation, Field(..., description=description or ""))
        else:
            fields[name] = (annotation | None, Field(None, description=description or ""))
    return create_model(model_name, **fields)


def _filter_specs(server: McpServer, specs: Sequence) -> list:
    if "*" in server.tools:
        return list(specs)
    allowed = set(server.tools)
    found = {getattr(spec, "name", "") for spec in specs}
    for wanted in server.tools:
        if wanted not in found:
            logger.warning("MCP server %s 白名单工具不存在：%s", server.name, wanted)
    return [spec for spec in specs if getattr(spec, "name", "") in allowed]


def _wrap_tool(server: McpServer, spec, host: McpHost) -> BaseTool:
    remote_name = spec.name
    local_name = f"mcp_{_sanitize(server.name)}_{_sanitize(remote_name)}"

    def _run(**kwargs):
        try:
            return host.call_tool(server.name, remote_name, kwargs)
        except Exception as exc:  # noqa: BLE001
            return f"错误：MCP 调用失败：{exc}"

    return StructuredTool.from_function(
        func=_run,
        name=local_name,
        description=spec.description or "",
        args_schema=_args_schema(server, spec),
    )


class McpHost:
    """后台事件循环上为每个 MCP server 保持一个 Client。同步侧通过线程安全调度调用。"""

    def __init__(self, servers: Sequence[McpServer]) -> None:
        self._servers = tuple(server for server in servers if server.tools)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_ready = threading.Event()
        self._stop: asyncio.Event | None = None
        self._clients: dict[str, Any] = {}
        self._session_tasks: list[asyncio.Task] = []
        self._started = False
        self._closed = False

    def start(self) -> tuple[BaseTool, ...]:
        if self._started:
            raise RuntimeError("McpHost 已经启动")
        if not self._servers:
            return ()
        self._started = True
        self._thread = threading.Thread(target=self._run_loop, name="mcp-event-loop", daemon=True)
        self._thread.start()
        if not self._loop_ready.wait(timeout=5):
            self.close()
            raise RuntimeError("MCP 后台事件循环未能启动")
        assert self._loop is not None
        try:
            discovered = asyncio.run_coroutine_threadsafe(
                self._start_sessions(), self._loop
            ).result(timeout=_DISCOVERY_BUDGET_SECONDS + 5)
        except Exception as exc:
            self.close()
            raise RuntimeError(f"MCP 启动失败：{type(exc).__name__}") from exc
        tools: list[BaseTool] = []
        for server, specs in discovered:
            if not specs:
                continue
            tools.extend(_wrap_tool(server, spec, self) for spec in _filter_specs(server, specs))
        return tuple(tools)

    def call_tool(self, server_name: str, tool_name: str, arguments: dict) -> str:
        loop = self._loop
        if self._closed or loop is None or self._thread is None or not self._thread.is_alive():
            raise RuntimeError(f"MCP server {server_name} 未连接")
        return asyncio.run_coroutine_threadsafe(
            self._invoke(server_name, tool_name, arguments),
            loop,
        ).result()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        loop = self._loop
        thread = self._thread
        if loop is None or thread is None:
            self._clients.clear()
            return
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        self._clients.clear()
        self._loop = None
        self._thread = None
        self._stop = None
        self._session_tasks = []

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._loop_ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _start_sessions(self) -> list[tuple[McpServer, list]]:
        loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        pending: list[tuple[McpServer, asyncio.Future]] = []
        for server in self._servers:
            ready: asyncio.Future = loop.create_future()
            task = loop.create_task(self._session(server, ready), name=f"mcp-session-{server.name}")
            self._session_tasks.append(task)
            pending.append((server, ready))
        results: list[tuple[McpServer, list]] = []
        for server, ready in pending:
            try:
                specs = await ready
            except Exception:  # noqa: BLE001
                specs = []
            results.append((server, list(specs or [])))
        return results

    async def _session(self, server: McpServer, ready: asyncio.Future) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _DISCOVERY_BUDGET_SECONDS
        last_exc: Exception | None = None
        stack = None
        try:
            for attempt in range(1, _DISCOVERY_ATTEMPTS + 1):
                remaining = deadline - loop.time()
                if remaining <= 0:
                    break
                try:
                    stack, client, specs = await _connect_and_discover(server, remaining)
                    self._clients[server.name] = client
                    if not ready.done():
                        ready.set_result(specs)
                    assert self._stop is not None
                    await self._stop.wait()
                    return
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    stack = None
                    if attempt == _DISCOVERY_ATTEMPTS:
                        break
                    delay = _DISCOVERY_RETRY_DELAYS[attempt - 1]
                    logger.warning(
                        "MCP 发现失败，准备重试 server=%s attempt=%d/%d error_type=%s",
                        server.name,
                        attempt,
                        _DISCOVERY_ATTEMPTS,
                        type(exc).__name__,
                    )
                    await asyncio.sleep(min(delay, max(0.0, deadline - loop.time())))
            if last_exc is not None:
                logger.warning("MCP 发现失败，已跳过 %s：%s", server.name, type(last_exc).__name__)
                if not ready.done():
                    ready.set_exception(last_exc)
            elif not ready.done():
                ready.set_result([])
        finally:
            self._clients.pop(server.name, None)
            if stack is not None:
                try:
                    await stack.aclose()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("MCP server %s 关闭会话失败：%s", server.name, type(exc).__name__)

    async def _invoke(self, server_name: str, tool_name: str, arguments: dict) -> str:
        started = time.perf_counter()
        try:
            client = self._clients.get(server_name)
            if client is None:
                raise RuntimeError(f"MCP server {server_name} 未连接")
            result = await client.call_tool(tool_name, arguments)
            text = _result_to_text(result)
            ok = not getattr(result, "is_error", False)
            elapsed = (time.perf_counter() - started) * 1000
            logger.log(
                logging.INFO if ok else logging.WARNING,
                "MCP 调用 server=%s tool=%s ok=%s duration_ms=%.1f result_chars=%d",
                server_name,
                tool_name,
                str(ok).lower(),
                elapsed,
                len(text),
            )
            return text if ok else f"错误：{text}"
        except Exception as exc:
            elapsed = (time.perf_counter() - started) * 1000
            logger.warning(
                "MCP 调用 server=%s tool=%s ok=false duration_ms=%.1f result_chars=0 error_type=%s",
                server_name,
                tool_name,
                elapsed,
                type(exc).__name__,
            )
            raise

    async def _shutdown(self) -> None:
        if self._stop is not None:
            self._stop.set()
        tasks = [task for task in self._session_tasks if not task.done()]
        if not tasks:
            return
        try:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        except asyncio.TimeoutError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
