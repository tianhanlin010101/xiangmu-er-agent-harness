"""全项目唯一认 provider 的地方。"""

from langchain_core.language_models import BaseChatModel
from langchain_openai import ChatOpenAI

from agent_app.config import Settings


def make_model(settings: Settings) -> BaseChatModel:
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
