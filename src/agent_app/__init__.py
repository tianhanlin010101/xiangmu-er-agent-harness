"""最小可执行中文智能体。

用途：作为整个应用的包入口。导入本包时加载 graph.builder，把 react 图注册进工厂。
输入：无（副作用导入）。
输出：无。之后用 AgentFactory.create("react", deps) 拿已编译的图。
"""

import agent_app.graph.builder as _builder  # noqa: F401
