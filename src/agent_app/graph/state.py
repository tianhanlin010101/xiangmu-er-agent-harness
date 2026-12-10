"""图状态。直接继承 MessagesState，不再声明 messages 字段。"""

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    pass
