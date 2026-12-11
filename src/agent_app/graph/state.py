"""图在节点之间传递的状态。

用途：MessagesState 自带 messages；本类再加记忆召回相关字段。
输入：invoke 时至少给 messages（HumanMessage）；可选 memory_recall=False 关闭本次召回。
输出：各节点写入 memory_prompt / memory_mode；agent、tools 向 messages 追加。
写入记忆不走这张状态表，由图外 MemoryCurator 完成。
"""

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    memory_prompt: str      # 渲染好的 <memory> 段；空串表示本次不注入
    memory_mode: str        # "on" | "off"，便于 --verbose 观察
    memory_recall: bool     # 默认 True；调用方写 False 即本次不查库
