"""语言模型构造。用途：对外只暴露 make_model。输入 Settings，输出 Chat 模型。"""

from agent_app.llm.factory import make_model

__all__ = ["make_model"]
