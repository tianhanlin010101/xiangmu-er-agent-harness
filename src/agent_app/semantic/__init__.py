"""语义层：认证指标定义 + 查口径/按口径取数。

用途：图内 semantic_gate 直接 find/执行。
输入：YAML 指标、RunContext 租户/店铺、period。
输出：候选口径，或带 metric_id/定义/时间/出处的查询结果。
"""

from agent_app.semantic.layer import SemanticLayer, build_semantic_layer

__all__ = ["SemanticLayer", "build_semantic_layer"]
