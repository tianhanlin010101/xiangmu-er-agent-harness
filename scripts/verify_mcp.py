"""发现 MCP 工具，并各调用一次 DeepWiki 与百炼。手动脚本，不调模型。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_env_values, load_settings
from agent_app.mcp import McpHost, load_mcp_servers


def _use_utf8_when_piped() -> None:
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _invoke(tool, args: dict, limit: int) -> str:
    result = tool.invoke(args)
    text = str(result)
    print(text[:limit])
    return text


def main() -> int:
    _use_utf8_when_piped()
    settings = load_settings()
    if not settings.mcp_config.strip():
        print("未配置 MCP_CONFIG。示例：MCP_CONFIG=mcp_servers.json")
        return 1
    servers = load_mcp_servers(settings.mcp_config_path, load_env_values())
    if not servers:
        print("没有可用的 MCP server")
        return 1
    host = McpHost(servers)
    try:
        tools = host.start()
        names = [tool.name for tool in tools]
        for server in servers:
            prefix = f"mcp_{server.name}_"
            found = [name for name in names if name.startswith(prefix)]
            print(f"{server.name}: " + (", ".join(found) if found else "（未发现工具）"))
        wiki = next((tool for tool in tools if tool.name.endswith("read_wiki_structure")), None)
        if wiki is None:
            print("未找到名字以 read_wiki_structure 结尾的工具")
            return 1
        try:
            wiki_text = _invoke(wiki, {"repoName": "modelcontextprotocol/servers"}, 500)
        except Exception as exc:  # noqa: BLE001
            print(f"调用失败：{exc}")
            return 1
        if wiki_text.startswith("错误："):
            return 1
        search = next((tool for tool in tools if tool.name.endswith("bailian_web_search")), None)
        if search is None:
            print("未找到名字以 bailian_web_search 结尾的工具")
            return 1
        try:
            search_text = _invoke(search, {"query": "阿里云百炼 MCP"}, 300)
        except Exception as exc:  # noqa: BLE001
            print(f"调用失败：{exc}")
            return 1
        if search_text.startswith("错误："):
            return 1
        return 0
    finally:
        host.close()


if __name__ == "__main__":
    raise SystemExit(main())
