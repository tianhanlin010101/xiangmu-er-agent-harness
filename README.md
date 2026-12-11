# 最小可执行智能体

一条链路：命令行提问，单智能体在模型和工具之间循环，然后给出回答。

计算走 `calculator`，当前时间走 `now`。

## 安装

需要 Python 3.11 或更高版本。在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .env.example .env
```

打开 `.env`，填入 DeepSeek 控制台申请的 `LLM_API_KEY`。`LLM_BASE_URL` 不要以 `/` 结尾。

`pip install -e .` 让 `python -m agent_app` 能导入 `src/agent_app`。

## 运行

```powershell
.\.venv\Scripts\python.exe -m agent_app "12*(3+4) 等于多少"
.\.venv\Scripts\python.exe -m agent_app --verbose "12*(3+4) 等于多少"
.\.venv\Scripts\python.exe -m agent_app --interactive
```

- 单次提问只把最终回答打到标准输出。
- `--verbose` 会逐行打印节点名，例如 `memory_gate`、`semantic_gate`、`agent`、`tools`。
- 不带问题或使用 `--interactive` 时进入问答，输入 `/exit` 退出。同一进程内、同一 `--session` 保留最近 10 对（1 问 + 1 答为一对）。
- 单对超过 2000 字符时，用模型浓缩成「原话 + 摘要」再入窗。
- `--no-memory` 关闭长期记忆读写，只保留窗口。
- `--no-recall` 只关闭长期记忆召回（仍会写入）；交互中用 `/off`、`/on` 切换，`/status` 查看。
- `--verbose` 会打印一行记忆状态，例如 `记忆：长期=PG(agent_memory) | 窗口=10 轮 | 注入上限=3000 token | 召回=开`。
- `--show-memory` 打印当前租户/店铺的长期条目和窗口快照。
- 未配置 Key 时打印修复指引，退出码为 1，不输出 traceback。
- 工具循环达到 `AGENT_MAX_STEPS` 时提示可能存在死循环，退出码为 2。

默认模型是 `deepseek-flash`。名字里带 `reasoner` 的模型会在启动时被拒绝。

## 记忆

图入口先注入记忆，再由 `semantic_gate` 分流指标问题和普通问题：

```
START → memory_gate → semantic_gate
                         ├─ metric    → metric_query → answer → END
                         ├─ ambiguous → clarify → END
                         ├─ none      → refuse → END
                         └─ general   → agent ⇄ tools → END
```

- **短期**：进程内最近 10 轮完整问答（`deque`），超出丢最旧；进程退出即消失。
- **长期**：按租户/店铺共享。`memory_batch` 只追加每 10 轮的归纳；`memory_entry` 保存当前态，同 key 以时间最新覆盖。换会话仍能召回店铺规矩。
- **召回**：默认开启，注入上限 3000 token；`memory_recall=False` 或 `--no-recall` 本次不查库，仍会写入。
- **写入**：图外 `MemoryCurator.after_turn`，图内只有只读的 `memory_gate`。
- `POSTGRES_DSN` 留空时长期记忆降级为空存储，对话不受影响。

## 语义层

四个认证收入口径在 `src/agent_app/semantic/metrics/`：GMV、签收收入、确认收入、回款。指标问题由 `semantic_gate` 接管：多候选必须用户选，单候选由 `metric_query` 执行认证 SQL。agent 只保留 `calculator` / `now`。

`SEMANTIC_ENABLED=false` 时所有问题走普通 ReAct。gate 分类不是 100%：误判为普通问题时代理没有指标工具，不会查错口径，但仍可能口头编数。查过数的轮次，`answer_metric` 会用代码把指标 ID、定义、时间、结果钉进最后一条 `AIMessage`（也因此会进记忆），不依赖模型自觉。宿主「口径信息」卡片只做兜底：正文已经带齐口径则不再追加。`ANSWER_CARD_ENABLED=false` 只关卡片，不影响 `AIMessage` 里的口径。详见 `语义层-能力边界.md`。

```powershell
# 灌 8 行金样例（2026-11：GMV 9400 / 签收 7800 / 确认 3300 / 回款 6730）
.\.venv\Scripts\python.exe scripts\seed_semantic_demo.py

# 不调模型：演示别名匹配与四口径（无 PG 时打印预期值）
.\.venv\Scripts\python.exe scripts\demo_semantic.py

# 单测；有 PG 时集成测试会自己建表并灌金样例
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration
```

## 扩展

新增一种智能体时，只加一个带装饰器的构建函数，并在使用前导入该模块。`container.py` 不用改。

```python
from langgraph.graph import END, START, StateGraph

from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.graph.state import AgentState


@AgentFactory.register("planner")
def build_planner(deps: Deps):
    g = StateGraph(AgentState)
    g.add_edge(START, END)
    return g.compile()
```

然后调用 `AgentFactory.create("planner", deps)`。
