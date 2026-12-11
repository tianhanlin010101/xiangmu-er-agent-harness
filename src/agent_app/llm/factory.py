"""构造对话模型。全项目只在这里认 LLM_PROVIDER。

用途：按 Settings 生成 ChatOpenAI（DeepSeek 兼容接口）。
输入：Settings（模型名、base_url、api_key、超时）。
输出：BaseChatModel。reasoner 类模型会拒绝（工具调用不稳定）。
"""

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from agent_app.config import Settings


def make_model(settings: Settings) -> BaseChatModel:
    """用途：创建模型客户端。输入：Settings。输出：可 bind_tools 的 Chat 模型。"""
    if settings.llm_provider != "deepseek":
        raise ValueError(
            f"不支持的 llm_provider: {settings.llm_provider}，目前只接受 deepseek"
        )
    # deepseek-reasoner 一类模型对 tools 支持不稳定，启动时直接拒绝。
    if "reasoner" in settings.llm_model.lower():
        raise ValueError(
            f"模型 {settings.llm_model} 不支持稳定的 function calling，请改用 deepseek-flash"
        )
    return ChatOpenAI(
        model=settings.llm_model,
        api_key=settings.llm_api_key.get_secret_value(),
        base_url=settings.llm_base_url,
        timeout=settings.llm_timeout,
        max_retries=settings.llm_max_retries,
        temperature=0,
    )
