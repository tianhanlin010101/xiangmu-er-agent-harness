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
- `--verbose` 会逐行打印节点名：`memory_gate`、`agent`、`tools`、`agent`。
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

图入口有一个 `memory_gate` 节点，由它决定本次是否注入长期记忆：

```
START → memory_gate → agent ⇄ tools → END
```

- **短期**：进程内最近 10 轮完整问答（`deque`），超出丢最旧；进程退出即消失。
- **长期**：按租户/店铺共享。`memory_batch` 只追加每 10 轮的归纳；`memory_entry` 保存当前态，同 key 以时间最新覆盖。换会话仍能召回店铺规矩。
- **召回**：默认开启，注入上限 3000 token；`memory_recall=False` 或 `--no-recall` 本次不查库，仍会写入。
- **写入**：图外 `MemoryCurator.after_turn`，图内只有只读的 `memory_gate`。
- `POSTGRES_DSN` 留空时长期记忆降级为空存储，对话不受影响。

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
