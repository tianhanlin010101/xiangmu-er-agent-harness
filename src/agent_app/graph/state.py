"""图在节点之间传递的状态。

用途：MessagesState 自带 messages；本类再加记忆召回和语义路由字段。
输入：invoke 时至少给 messages（HumanMessage）；可选 memory_recall=False 关闭本次召回。
输出：各节点写入 memory_prompt / semantic_route / metric_result 等；agent、tools 向 messages 追加。
写入记忆不走这张状态表，由图外 MemoryCurator 完成。
"""

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    memory_prompt: str      # 渲染好的 <memory> 段；空串表示本次不注入
    memory_mode: str        # "on" | "off"，便于 --verbose 观察
    memory_recall: bool     # 默认 True；调用方写 False 即本次不查库
    semantic_route: str     # metric / ambiguous / none / general
    semantic_query: str
    semantic_period: str    # last_month / this_month / last_7_days
    semantic_period_assumed: bool
    semantic_refuse_reason: str
    metric_candidates: list[dict]
    metric_id: str
    metric_result: dict
    metric_error: str
    pending_choice: str  # wait_choice 的 resume 文本；不进 messages
