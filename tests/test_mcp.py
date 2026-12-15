"""MCP 常驻会话、白名单、分页与日志。全部离线，不访问网络。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from agent_app.config import Settings, load_env_values
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.mcp import (
    McpHost,
    McpServer,
    _list_all_tools,
    _result_to_text,
    load_mcp_servers,
)

CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="mcp-s", request_id="r")
CONFIG = {
    "configurable": {"ctx": CTX, "thread_id": CTX.session_id},
    "recursion_limit": 8,
}

SCHEMA = {
    "type": "object",
    "properties": {
        "repoName": {"type": "string", "description": "GitHub repository"},
    },
    "required": ["repoName"],
}

DEEPWIKI = McpServer(
    name="deepwiki",
    url="https://mcp.deepwiki.com/mcp",
    headers={},
    tools=("*",),
)
BAILIAN = McpServer(
    name="bailian",
    url="https://example.invalid/mcp",
    headers={"Authorization": "Bearer secret-key"},
    tools=("*",),
)


def _spec(name: str = "read_wiki_structure", description: str = "Read wiki structure"):
    return SimpleNamespace(name=name, description=description, input_schema=SCHEMA)


def _write_config(path: Path, servers: dict) -> Path:
    path.write_text(json.dumps({"servers": servers}, ensure_ascii=False), encoding="utf-8")
    return path


def _settings(**kwargs) -> Settings:
    values = {
        "llm_api_key": "sk-test",
        "postgres_dsn": "",
        "memory_enabled": False,
        "interrupt_enabled": False,
        "skills_dir": "",
        "mcp_config": "",
        "kb_ids": "",
    }
    values.update(kwargs)
    return Settings(**values)


class ScriptedModel:
    def __init__(self, replies: list[AIMessage]) -> None:
        self.replies = list(replies)
        self.bound_tool_names: list[str] = []

    def invoke(self, messages, config=None, **kwargs):
        assert self.replies, "脚本用尽：疑似多跑了一轮"
        return self.replies.pop(0)

    def bind_tools(self, tools, **kwargs):
        self.bound_tool_names = [item.name for item in tools]
        return self


class FakeClient:
    def __init__(
        self,
        *,
        tools=None,
        pages=None,
        call_text="wiki structure",
        is_error=False,
        call_exc=None,
    ) -> None:
        self.tools = list(tools or [_spec()])
        self.pages = pages
        self.call_text = call_text
        self.is_error = is_error
        self.call_exc = call_exc
        self.cursors: list = []
        self.calls: list[tuple] = []

    async def list_tools(self, cursor=None):
        self.cursors.append(cursor)
        if self.pages is not None:
            specs, nxt = self.pages[cursor]
            return SimpleNamespace(tools=specs, next_cursor=nxt)
        return SimpleNamespace(tools=list(self.tools), next_cursor=None)

    async def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        if self.call_exc is not None:
            raise self.call_exc
        return SimpleNamespace(
            content=[SimpleNamespace(text=self.call_text)],
            is_error=self.is_error,
        )


def _open_with(client, *, fail_for: set[str] | None = None, fail_times: int = 0):
    fails = {"n": 0}
    fail_for = fail_for or set()

    @asynccontextmanager
    async def fake_open(server: McpServer):
        if server.name in fail_for:
            raise RuntimeError("down")
        if fail_times:
            fails["n"] += 1
            if fails["n"] <= fail_times:
                raise RuntimeError("down")
        yield client

    return fake_open


def test_load_servers_expands_header(tmp_path: Path) -> None:
    path = _write_config(
        tmp_path / "mcp.json",
        {
            "deepwiki": {"url": "https://mcp.deepwiki.com/mcp", "tools": ["*"]},
            "bailian": {
                "url": "https://example.invalid/mcp",
                "headers": {"Authorization": "Bearer ${DASHSCOPE_API_KEY}"},
                "tools": ["*"],
            },
        },
    )
    servers = load_mcp_servers(path, {"DASHSCOPE_API_KEY": "secret-key"})
    assert [item.name for item in servers] == ["deepwiki", "bailian"]
    assert servers[0].headers == {}
    assert servers[1].headers == {"Authorization": "Bearer secret-key"}


def test_missing_env_skips_that_server(tmp_path: Path, caplog) -> None:
    path = _write_config(
        tmp_path / "mcp.json",
        {
            "deepwiki": {"url": "https://mcp.deepwiki.com/mcp", "tools": ["*"]},
            "bailian": {
                "url": "https://example.invalid/mcp",
                "headers": {"Authorization": "Bearer ${DASHSCOPE_API_KEY}"},
                "tools": ["*"],
            },
        },
    )
    with caplog.at_level(logging.WARNING):
        servers = load_mcp_servers(path, {})
    assert [item.name for item in servers] == ["deepwiki"]
    joined = " ".join(record.message for record in caplog.records)
    assert "bailian" in joined
    assert "DASHSCOPE_API_KEY" in joined
    assert "secret-key" not in joined
    assert "Bearer" not in joined


def test_bad_config_skips_without_raising(tmp_path: Path, caplog) -> None:
    missing = tmp_path / "nope.json"
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    incomplete = _write_config(tmp_path / "incomplete.json", {"wiki": {}})
    with caplog.at_level(logging.WARNING):
        assert load_mcp_servers(None, {}) == ()
        assert load_mcp_servers(missing, {}) == ()
        assert load_mcp_servers(broken, {}) == ()
        assert load_mcp_servers(incomplete, {}) == ()
    messages = " ".join(record.message for record in caplog.records)
    assert "不存在" in messages
    assert "JSON 非法" in messages
    assert "wiki" in messages


def test_connection_reused_until_close(monkeypatch) -> None:
    client = FakeClient()
    enters: list[str] = []
    exits: list[str] = []

    @asynccontextmanager
    async def fake_open(server: McpServer):
        enters.append(server.name)
        try:
            yield client
        finally:
            exits.append(server.name)

    monkeypatch.setattr("agent_app.mcp._open_client", fake_open)
    host = McpHost((DEEPWIKI,))
    try:
        tools = host.start()
        assert tools[0].invoke({"repoName": "a"}) == "wiki structure"
        assert tools[0].invoke({"repoName": "b"}) == "wiki structure"
        assert enters == ["deepwiki"]
        assert exits == []
        assert client.calls == [
            ("read_wiki_structure", {"repoName": "a"}),
            ("read_wiki_structure", {"repoName": "b"}),
        ]
    finally:
        host.close()
    assert exits == ["deepwiki"]


def test_invoke_is_error_and_required_schema(monkeypatch) -> None:
    client = FakeClient(is_error=True, call_text="boom")
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    host = McpHost((DEEPWIKI,))
    try:
        tools = host.start()
        result = tools[0].invoke({"repoName": "modelcontextprotocol/servers"})
        assert result.startswith("错误：")
        with pytest.raises(ValidationError):
            tools[0].invoke({})
    finally:
        host.close()


def test_close_stops_thread_and_is_idempotent(monkeypatch) -> None:
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(FakeClient()))
    host = McpHost((DEEPWIKI,))
    tools = host.start()
    thread = host._thread
    assert thread is not None and thread.is_alive()
    host.close()
    assert thread.is_alive() is False
    host.close()
    with pytest.raises(RuntimeError, match="未连接"):
        host.call_tool("deepwiki", "read_wiki_structure", {"repoName": "x"})
    wrapped = tools[0].invoke({"repoName": "x"})
    assert wrapped.startswith("错误：MCP 调用失败：")


def test_hanging_connect_skips_only_that_server(monkeypatch, caplog) -> None:
    monkeypatch.setattr("agent_app.mcp._DISCOVERY_BUDGET_SECONDS", 0.2)
    monkeypatch.setattr("agent_app.mcp._DISCOVERY_RETRY_DELAYS", (0, 0))
    client = FakeClient()

    @asynccontextmanager
    async def fake_open(server: McpServer):
        if server.name == "bailian":
            await asyncio.sleep(30)
        yield client

    monkeypatch.setattr("agent_app.mcp._open_client", fake_open)
    host = McpHost((BAILIAN, DEEPWIKI))
    try:
        with caplog.at_level(logging.WARNING):
            started = time.perf_counter()
            tools = host.start()
            elapsed = time.perf_counter() - started
        assert elapsed < 5
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
        joined = caplog.text
        assert "bailian" in joined
        assert "TimeoutError" in joined
    finally:
        host.close()


def test_one_server_start_failure_keeps_the_other(monkeypatch, caplog) -> None:
    monkeypatch.setattr("agent_app.mcp._DISCOVERY_RETRY_DELAYS", (0, 0))
    client = FakeClient()
    monkeypatch.setattr(
        "agent_app.mcp._open_client",
        _open_with(client, fail_for={"bailian"}),
    )
    host = McpHost((BAILIAN, DEEPWIKI))
    try:
        with caplog.at_level(logging.WARNING):
            tools = host.start()
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
        assert tools[0].invoke({"repoName": "x"}) == "wiki structure"
        assert any("bailian" in record.message for record in caplog.records)
        assert any("attempt=1/3" in record.message for record in caplog.records)
    finally:
        host.close()


def test_empty_config_does_not_start_host() -> None:
    deps = build_deps(
        _settings(mcp_config=""),
        model=ScriptedModel([AIMessage(content="好的。")]),
    )
    try:
        assert deps.mcp_host is None
        assert all(not name.startswith("mcp_") for name in deps.tool_map)
    finally:
        if deps.mcp_host is not None:
            deps.mcp_host.close()


def test_build_deps_registers_prefixed_tools(monkeypatch, tmp_path: Path) -> None:
    path = _write_config(
        tmp_path / "mcp.json",
        {"deepwiki": {"url": "https://example.invalid/mcp", "tools": ["read_wiki_structure"]}},
    )
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(FakeClient()))
    deps = build_deps(
        _settings(mcp_config=str(path)),
        model=ScriptedModel([AIMessage(content="好的。")]),
    )
    try:
        assert "mcp_deepwiki_read_wiki_structure" in deps.tool_map
        assert "calculator" in deps.tool_map
        assert deps.mcp_host is not None
    finally:
        if deps.mcp_host is not None:
            deps.mcp_host.close()


def test_graph_invokes_prefixed_mcp_tool(monkeypatch, tmp_path: Path) -> None:
    path = _write_config(
        tmp_path / "mcp.json",
        {"deepwiki": {"url": "https://example.invalid/mcp", "tools": ["read_wiki_structure"]}},
    )
    monkeypatch.setattr(
        "agent_app.mcp._open_client",
        _open_with(FakeClient(call_text="structure: README")),
    )
    model = ScriptedModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "mcp_deepwiki_read_wiki_structure",
                        "args": {"repoName": "modelcontextprotocol/servers"},
                        "id": "call-mcp",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="仓库有 README。"),
        ]
    )
    deps = build_deps(_settings(mcp_config=str(path)), model=model)
    try:
        result = build_react(deps).invoke(
            {"messages": [HumanMessage(content="查文档结构")], "memory_recall": False},
            CONFIG,
        )
        tools = [item for item in result["messages"] if isinstance(item, ToolMessage)]
        assert len(tools) == 1
        assert tools[0].name == "mcp_deepwiki_read_wiki_structure"
        assert tools[0].content == "structure: README"
        assert result["messages"][-1].content == "仓库有 README。"
    finally:
        if deps.mcp_host is not None:
            deps.mcp_host.close()


def test_load_env_values_file_then_process_env(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MCP_TEST_VAR=fromfile\n", encoding="utf-8")
    monkeypatch.setattr("agent_app.config.ENV_FILE", env_file)
    monkeypatch.delenv("MCP_TEST_VAR", raising=False)
    assert load_env_values()["MCP_TEST_VAR"] == "fromfile"
    monkeypatch.setenv("MCP_TEST_VAR", "fromenv")
    assert load_env_values()["MCP_TEST_VAR"] == "fromenv"


def test_whitelist_wraps_only_listed_tools(monkeypatch) -> None:
    client = FakeClient(tools=[_spec("read_wiki_structure"), _spec("ask_wiki_question")])
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    server = McpServer(
        name="deepwiki",
        url="https://example.invalid/mcp",
        headers={},
        tools=("read_wiki_structure",),
    )
    host = McpHost((server,))
    try:
        tools = host.start()
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
    finally:
        host.close()


def test_missing_or_empty_tools_skips_discovery(monkeypatch, tmp_path: Path, caplog) -> None:
    called: list[str] = []

    @asynccontextmanager
    async def boom(server: McpServer):
        called.append(server.name)
        yield FakeClient()

    monkeypatch.setattr("agent_app.mcp._open_client", boom)
    missing = _write_config(tmp_path / "missing.json", {"deepwiki": {"url": "https://example.invalid/mcp"}})
    empty = _write_config(
        tmp_path / "empty.json",
        {"deepwiki": {"url": "https://example.invalid/mcp", "tools": []}},
    )
    with caplog.at_level(logging.WARNING):
        host_missing = McpHost(load_mcp_servers(missing, {}))
        host_empty = McpHost(load_mcp_servers(empty, {}))
        host_none = McpHost((McpServer("deepwiki", "https://example.invalid/mcp", {}),))
        assert host_missing.start() == ()
        assert host_empty.start() == ()
        assert host_none.start() == ()
        host_missing.close()
        host_empty.close()
        host_none.close()
    assert called == []
    assert host_missing._thread is None
    assert any("不暴露工具" in record.message or "跳过发现" in record.message for record in caplog.records)


def test_wildcard_exposes_all_tools(monkeypatch) -> None:
    client = FakeClient(tools=[_spec("read_wiki_structure"), _spec("ask_wiki_question")])
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    server = McpServer(
        name="deepwiki",
        url="https://example.invalid/mcp",
        headers={},
        tools=("*", "ignored"),
    )
    host = McpHost((server,))
    try:
        tools = host.start()
        assert [tool.name for tool in tools] == [
            "mcp_deepwiki_read_wiki_structure",
            "mcp_deepwiki_ask_wiki_question",
        ]
    finally:
        host.close()


def test_unknown_whitelist_name_warns_and_keeps_rest(monkeypatch, caplog) -> None:
    client = FakeClient(tools=[_spec("read_wiki_structure"), _spec("ask_wiki_question")])
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    server = McpServer(
        name="deepwiki",
        url="https://example.invalid/mcp",
        headers={},
        tools=("read_wiki_structure", "nope"),
    )
    host = McpHost((server,))
    try:
        with caplog.at_level(logging.WARNING):
            tools = host.start()
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
        assert any("nope" in record.message for record in caplog.records)
    finally:
        host.close()


def test_illegal_tools_skips_server_keeps_other(tmp_path: Path, caplog) -> None:
    path = _write_config(
        tmp_path / "mcp.json",
        {
            "bad": {"url": "https://example.invalid/mcp", "tools": [1, 2]},
            "deepwiki": {"url": "https://mcp.deepwiki.com/mcp", "tools": ["*"]},
        },
    )
    with caplog.at_level(logging.WARNING):
        servers = load_mcp_servers(path, {})
    assert [item.name for item in servers] == ["deepwiki"]
    assert any("bad" in record.message for record in caplog.records)


def test_discover_paginates_until_cursor_empty() -> None:
    client = FakeClient(
        pages={
            None: ([_spec("page_one")], "p2"),
            "p2": ([_spec("page_two")], None),
        }
    )
    specs = asyncio.run(_list_all_tools(client))
    assert [spec.name for spec in specs] == ["page_one", "page_two"]
    assert client.cursors == [None, "p2"]


def test_discover_stops_on_repeated_cursor(caplog) -> None:
    client = FakeClient(pages={None: ([_spec("loop")], "p2"), "p2": ([_spec("loop")], "p2")})
    with caplog.at_level(logging.WARNING):
        specs = asyncio.run(_list_all_tools(client))
    assert [spec.name for spec in specs] == ["loop", "loop"]
    assert any("cursor 重复" in record.message for record in caplog.records)


def test_discover_without_next_cursor_calls_once() -> None:
    client = FakeClient()
    specs = asyncio.run(_list_all_tools(client))
    assert [spec.name for spec in specs] == ["read_wiki_structure"]
    assert client.cursors == [None]


def test_call_tool_logs_success(monkeypatch, caplog) -> None:
    client = FakeClient(call_text="hello")
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    host = McpHost((DEEPWIKI,))
    try:
        with caplog.at_level(logging.INFO):
            host.start()
            text = host.call_tool("deepwiki", "read_wiki_structure", {"repoName": "x"})
        assert text == "hello"
        joined = caplog.text
        assert "server=deepwiki" in joined
        assert "tool=read_wiki_structure" in joined
        assert "ok=true" in joined
        assert "duration_ms=" in joined
        assert "result_chars=5" in joined
    finally:
        host.close()


def test_call_tool_logs_is_error(monkeypatch, caplog) -> None:
    client = FakeClient(call_text="boom", is_error=True)
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    host = McpHost((DEEPWIKI,))
    try:
        with caplog.at_level(logging.INFO):
            host.start()
            text = host.call_tool("deepwiki", "read_wiki_structure", {"repoName": "x"})
        assert text.startswith("错误：")
        assert "ok=false" in caplog.text
        assert any(record.levelno == logging.WARNING for record in caplog.records if "MCP 调用" in record.message)
    finally:
        host.close()


def test_call_tool_logs_exception_and_reraises(monkeypatch, caplog) -> None:
    client = FakeClient(call_exc=RuntimeError("nope"))
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client))
    host = McpHost((DEEPWIKI,))
    try:
        host.start()
        with caplog.at_level(logging.WARNING), pytest.raises(RuntimeError, match="nope"):
            host.call_tool("deepwiki", "read_wiki_structure", {"repoName": "x"})
        joined = caplog.text
        assert "ok=false" in joined
        assert "error_type=RuntimeError" in joined
        assert "result_chars=0" in joined
        assert "nope" not in joined
    finally:
        host.close()


def test_call_tool_log_omits_args_and_headers(monkeypatch, caplog) -> None:
    secret_arg = "SECRET_PARAM_xyz"
    secret_key = "sk-fake-header-key"
    server = McpServer(
        name="bailian",
        url="https://example.invalid/mcp",
        headers={"Authorization": f"Bearer {secret_key}"},
        tools=("*",),
    )
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(FakeClient(call_text="ok")))
    host = McpHost((server,))
    try:
        with caplog.at_level(logging.INFO):
            host.start()
            host.call_tool("bailian", "bailian_web_search", {"query": secret_arg})
        joined = caplog.text
        assert secret_arg not in joined
        assert secret_key not in joined
        assert "Bearer" not in joined
        assert "server=bailian" in joined
        assert "tool=bailian_web_search" in joined
        assert "ok=true" in joined
    finally:
        host.close()


def test_discover_retries_then_succeeds(monkeypatch, caplog) -> None:
    monkeypatch.setattr("agent_app.mcp._DISCOVERY_RETRY_DELAYS", (0, 0))
    client = FakeClient()
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(client, fail_times=2))
    host = McpHost((DEEPWIKI,))
    try:
        with caplog.at_level(logging.WARNING):
            tools = host.start()
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
        assert any("attempt=1/3" in record.message for record in caplog.records)
        assert any("attempt=2/3" in record.message for record in caplog.records)
    finally:
        host.close()


def test_discover_all_retries_fail_skips_only_that_server(monkeypatch, caplog) -> None:
    monkeypatch.setattr("agent_app.mcp._DISCOVERY_RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(
        "agent_app.mcp._open_client",
        _open_with(FakeClient(), fail_for={"bailian"}),
    )
    host = McpHost((BAILIAN, DEEPWIKI))
    try:
        with caplog.at_level(logging.WARNING):
            tools = host.start()
        assert [tool.name for tool in tools] == ["mcp_deepwiki_read_wiki_structure"]
        assert any("已跳过 bailian" in record.message for record in caplog.records)
        assert "RuntimeError" in caplog.text
    finally:
        host.close()


def test_result_to_text_concat_and_truncate() -> None:
    concat = _result_to_text(
        SimpleNamespace(
            content=[SimpleNamespace(text="hello"), SimpleNamespace(text=" world")],
            structured_content=None,
        )
    )
    assert concat == "hello world"
    long = "x" * 8100
    truncated = _result_to_text(SimpleNamespace(content=[SimpleNamespace(text=long)]))
    assert truncated.endswith("…（结果过长已截断）")
    assert truncated.startswith("x" * 8000)


def test_start_twice_raises(monkeypatch) -> None:
    monkeypatch.setattr("agent_app.mcp._open_client", _open_with(FakeClient()))
    host = McpHost((DEEPWIKI,))
    try:
        host.start()
        with pytest.raises(RuntimeError, match="已经启动"):
            host.start()
    finally:
        host.close()
