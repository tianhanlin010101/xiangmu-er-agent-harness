from __future__ import annotations

from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.builder import build_react
from agent_app.skills import SkillLibrary
from agent_app.tools.skill import make_skill_tool

ROOT = Path(__file__).resolve().parents[1]
CTX = RunContext(tenant_id="demo", store_id="store-1", session_id="skill-s", request_id="r")
CONFIG = {
    "configurable": {"ctx": CTX, "thread_id": CTX.session_id},
    "recursion_limit": 8,
}


def _write_skill(folder: Path, name: str, description: str, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    folder.joinpath("SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )


class CapturingModel:
    def __init__(self, replies: list[AIMessage] | None = None) -> None:
        self.replies = list(replies or [AIMessage(content="好的。")])
        self.payloads: list = []
        self.bound_tool_names: list[str] = []

    def invoke(self, messages, config=None, **kwargs):
        self.payloads.append(messages)
        return self.replies.pop(0)

    def bind_tools(self, tools, **kwargs):
        self.bound_tool_names = [item.name for item in tools]
        return self


def test_scan_parses_name_and_body_without_frontmatter(tmp_path: Path) -> None:
    _write_skill(tmp_path / "refund-answer", "refund-answer", "退款咨询", "# 退款咨询\n只用政策。")
    lib = SkillLibrary(tmp_path)
    catalog = lib.catalog()
    assert "refund-answer" in catalog
    assert "退款咨询" in catalog
    assert "只用政策" not in catalog
    body = lib.body("refund-answer")
    assert body is not None
    assert body.startswith("# 退款咨询")
    assert "---" not in body
    assert "name:" not in body


def test_bad_file_is_skipped(tmp_path: Path, caplog) -> None:
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "SKILL.md").write_text("不是 frontmatter", encoding="utf-8")
    _write_skill(tmp_path / "ok", "ok-skill", "正常技能", "正文")
    lib = SkillLibrary(tmp_path)
    assert "ok-skill" in lib.catalog()
    assert lib.body("ok-skill") == "正文"
    assert lib.body("broken") is None
    assert any("跳过" in record.message for record in caplog.records)


def test_duplicate_name_keeps_first_path(tmp_path: Path) -> None:
    _write_skill(tmp_path / "alpha", "same", "先扫到的", "A")
    _write_skill(tmp_path / "beta", "same", "后扫到的", "B")
    lib = SkillLibrary(tmp_path)
    assert lib.body("same") == "A"
    assert "先扫到的" in lib.catalog()
    assert "后扫到的" not in lib.catalog()


def test_empty_or_missing_dir(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert SkillLibrary(empty).catalog() == ""
    assert SkillLibrary(empty).body("x") is None
    assert SkillLibrary(tmp_path / "missing").catalog() == ""
    assert SkillLibrary("").catalog() == ""
    assert SkillLibrary(None).body("x") is None


def test_skill_tool_returns_body_or_error(tmp_path: Path) -> None:
    _write_skill(tmp_path / "demo", "demo", "说明", "完整正文")
    tool = make_skill_tool(SkillLibrary(tmp_path))
    assert tool.invoke({"name": "demo"}) == "完整正文"
    unknown = tool.invoke({"name": "nope"})
    assert unknown.startswith("错误：")
    assert "nope" in unknown


def test_deps_injects_catalog_not_body(tmp_path: Path) -> None:
    _write_skill(
        tmp_path / "refund-answer",
        "refund-answer",
        "回答退款问题",
        "# 退款咨询\n调用 kb_search",
    )
    model = CapturingModel()
    deps = build_deps(
        Settings(
            llm_api_key="sk-test",
            postgres_dsn="",
            memory_enabled=False,
            interrupt_enabled=False,
            skills_dir=str(tmp_path),
            mcp_config="",
        ),
        model=model,
    )
    assert "skill" in deps.tool_map
    build_react(deps).invoke(
        {"messages": [HumanMessage(content="你好")], "memory_recall": False},
        CONFIG,
    )
    assert "skill" in model.bound_tool_names
    system = model.payloads[0][0].content
    assert "可用技能" in system
    assert "refund-answer" in system
    assert "回答退款问题" in system
    assert "调用 kb_search" not in system
    assert "# 退款咨询" not in system


def test_skill_tool_end_to_end(tmp_path: Path) -> None:
    _write_skill(tmp_path / "refund-answer", "refund-answer", "退款咨询", "只用检索结果回答。")
    model = CapturingModel(
        [
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "skill",
                        "args": {"name": "refund-answer"},
                        "id": "call-skill",
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="按政策处理。"),
        ]
    )
    deps = build_deps(
        Settings(
            llm_api_key="sk-test",
            postgres_dsn="",
            memory_enabled=False,
            interrupt_enabled=False,
            skills_dir=str(tmp_path),
            mcp_config="",
        ),
        model=model,
    )
    result = build_react(deps).invoke(
        {"messages": [HumanMessage(content="能不能退货")], "memory_recall": False},
        CONFIG,
    )
    tools = [item for item in result["messages"] if isinstance(item, ToolMessage)]
    assert len(tools) == 1
    assert tools[0].name == "skill"
    assert tools[0].content == "只用检索结果回答。"
    assert result["messages"][-1].content == "按政策处理。"


def test_empty_folder_does_not_register_skill_tool(tmp_path: Path) -> None:
    deps = build_deps(
        Settings(
            llm_api_key="sk-test",
            postgres_dsn="",
            memory_enabled=False,
            interrupt_enabled=False,
            skills_dir=str(tmp_path),
            mcp_config="",
        ),
        model=CapturingModel(),
    )
    assert "skill" not in deps.tool_map
    assert deps.skills.catalog() == ""


def test_skills_resolve_from_project_root(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    deps = build_deps(
        Settings(
            llm_api_key="sk-test",
            postgres_dsn="",
            memory_enabled=False,
            interrupt_enabled=False,
            skills_dir="skills",
            mcp_config="",
        ),
        model=CapturingModel(),
    )
    assert "skill" in deps.tool_map
    assert "refund-answer" in deps.skills.catalog()


def test_empty_skills_dir_does_not_register_tool() -> None:
    deps = build_deps(
        Settings(
            llm_api_key="sk-test",
            postgres_dsn="",
            memory_enabled=False,
            interrupt_enabled=False,
            skills_dir="",
            mcp_config="",
        ),
        model=CapturingModel(),
    )
    assert "skill" not in deps.tool_map
    assert deps.skills.catalog() == ""


def test_repo_skills_catalog_lists_three() -> None:
    folder = ROOT / "skills"
    if not folder.is_dir():
        return
    catalog = SkillLibrary(folder).catalog()
    assert "refund-answer" in catalog
    assert "discount-calc" in catalog
    assert "complaint-reply" in catalog
    assert "# 退款咨询" not in catalog
