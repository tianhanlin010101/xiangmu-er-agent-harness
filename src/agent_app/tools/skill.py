"""按名称读取技能正文。不接受路径，不执行脚本。"""

from __future__ import annotations

from langchain_core.tools import BaseTool, tool

from agent_app.skills import SkillLibrary


def make_skill_tool(library: SkillLibrary) -> BaseTool:
    @tool
    def skill(name: str) -> str:
        """按名称读取技能说明全文。输入：系统提示「可用技能」目录中的 name。输出：技能正文；未知名称返回「错误：…」。"""
        body = library.body(name)
        if body is None:
            return f"错误：未知技能 {name}。"
        return body

    return skill
