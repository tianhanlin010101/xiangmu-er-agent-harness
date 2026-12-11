# 语义层：方案 A 硬路由实现方案 v2

> 已落地。后续清理已删除 LangChain 版 `find_metric` / `query_metric` 工具，查询只走 `metric_query`。
>
> 目标：指标问题由 `semantic_gate` + `metric_query` 接管，agent 只保留 `calculator` / `now`。
>
> 本次只做核心硬路由，不做 `describe`、checkpointer、“第一个”、后台、血缘、权限。

---

## 0. 与 v1 的关键差异

| 项 | v1 | v2 |
| --- | --- | --- |
| 判定顺序 | 先 `find` | 先 `semantic_enabled` → 不支持时段 → 精确 ID → `find` |
| `semantic_enabled=false` | 没写 | 直接 `general`，不查指标 |
| 不支持时段 | 只在文字里说 | gate 第一优先级拒答，不静默当上月 |
| draft / deprecated ID | 文字说 `none`，伪代码会掉 `general` | 精确命中后先判状态，直接 `none` |
| 系统提示词 | 仍教模型调 `find_metric` | 删掉指标工具指令 |
| 测试日期 | “签收收入 → 7800”赌系统时间 | 显式固定时间 / monkeypatch `resolve_period` |
| `semantic_resolution_id` | 留在 state | 删除，没有消费者 |
| 集成测试 | 依赖当前日期 | 固定 2026-11 金样例 |

---

## 1. 必须遵守的判定顺序

```
1. semantic_enabled == false        → general
2. 命中不支持的时段（去年/同比/昨天…）→ none
3. 精确 metric_id
     ├─ certified                   → metric
     └─ draft / deprecated          → none
4. 名称/别名匹配
     ├─ 1 个 certified             → metric
     ├─ 多个 certified             → ambiguous
     └─ 0 个
          ├─ 像指标问题             → none
          └─ 不像                   → general
```

对应示例：

| 输入 | 路由 | 结果 |
| --- | --- | --- |
| 上月收入多少 | `ambiguous` | 列 4 个口径，不给数 |
| 签收收入 | `metric` | 查默认上月 |
| 上月签收收入是多少 | `metric` | 查上月签收 |
| 营收 | `ambiguous` | 签收收入 vs 确认营收 |
| 利润是多少 | `none` | 拒答 |
| 去年收入 / 同比 | `none` | 拒答，先说“只支持上月/本月/近 7 天” |
| revenue.signed | `metric` | 按 ID 查 |
| revenue.draft | `none` | 未认证，拒答 |
| 你好 / 怎么创建订单 | `general` | 普通 ReAct |
| 12*(3+4) 等于多少 | `general` | `calculator` |

**已知取舍**：`签收收入是什么意思` 会命中唯一指标并查数；本次不做 `describe` 路由，后续再加。

---

## 2. 文件改动清单

| 文件 | 改动 |
| --- | --- |
| `src/agent_app/graph/state.py` | 增加语义路由字段 |
| `src/agent_app/semantic/periods.py` | 增加 `parse_period` |
| `src/agent_app/graph/semantic.py` | 新增 gate / metric_query / answer / clarify / refuse |
| `src/agent_app/graph/builder.py` | 加节点和条件边 |
| `src/agent_app/container.py` | 语义工具不再挂在 agent |
| `src/agent_app/config.py` | 删除系统提示词里的指标工具指令 |
| `src/agent_app/__main__.py` | `--verbose` 帮助文本更新 |
| `tests/test_semantic_gate.py` | 新增 |
| `tests/test_semantic_graph.py` | 新增 |
| `tests/test_semantic_context.py` | 删除 `call_tools + find_metric` 用例 |
| `tests/test_answer.py` | 可补一条合成 ToolMessage 用例 |
| `README.md` | 更新拓扑、工具说明、`--verbose` |
| `语义层-能力边界.md` | 更新“已改图”的说明 |

不要改：

- `answer.py`（口径卡片已经验收）；
- `memory/`；
- `semantic/tools.py`、`semantic/executor.py`、`semantic/layer.py`、`semantic/models.py`；
- 指标 YAML / SQL。

---

## 3. `graph/state.py`

```python
class AgentState(MessagesState):
    memory_prompt: str
    memory_mode: str
    memory_recall: bool

    semantic_route: str              # metric / ambiguous / none / general
    semantic_query: str
    semantic_period: str             # last_month / this_month / last_7_days
    semantic_period_assumed: bool
    semantic_refuse_reason: str
    metric_candidates: list[dict]
    metric_id: str
    metric_result: dict
    metric_error: str
```

不再保留 `semantic_resolution_id`；没有消费者。

---

## 4. `semantic/periods.py` 增加 `parse_period`

```python
import re

UNSUPPORTED_PERIOD_WORDS = (
    "昨天", "昨日", "本周", "上周", "同比", "环比",
    "今年", "去年", "近30天", "近三个月", "近一年",
)


def parse_period(text: str) -> tuple[str, bool, bool]:
    """返回值：(period, assumed, unsupported)。"""
    compact = re.sub(r"\s+", "", text or "")

    if any(word in compact for word in UNSUPPORTED_PERIOD_WORDS):
        return "last_month", True, True

    if any(word in compact for word in ("上月", "上个月", "上一个月")):
        return "last_month", False, False

    if any(word in compact for word in ("本月", "这个月", "当月")):
        return "this_month", False, False

    if any(word in compact for word in ("近7天", "最近7天", "过去7天", "近一周", "最近一周")):
        return "last_7_days", False, False

    return "last_month", True, False
```

`resolve_period` 保持不变。

---

## 5. `graph/semantic.py`

```python
"""语义硬路由节点：gate / metric_query / answer / clarify / refuse。"""

from __future__ import annotations

import json
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from agent_app.deps import Deps, RunContext
from agent_app.graph.state import AgentState
from agent_app.semantic.models import Metric, MetricCandidate
from agent_app.semantic.periods import parse_period, resolve_period
from agent_app.semantic.resolver import difference

SEMANTIC_ANSWER_PROMPT = """你是数据助手。只能根据下面的认证指标结果回答，不得编造。
必须说明：指标名称、定义、时间范围。
如果 rows 为空，明确说“该口径下没有数据”。
不要调用工具，不要写 SQL。"""

METRIC_HINTS = (
    "收入", "营收", "gmv", "回款", "利润", "毛利", "净利",
    "客单价", "转化率", "退款", "金额", "订单", "销售额", "用户数",
)
MEASURE_HINTS = ("多少", "几", "同比", "环比", "趋势", "统计", "指标", "数据", "查", "算")
UNSUPPORTED_PERIOD_MESSAGE = "暂不支持该时间口径，目前只支持上月、本月、近 7 天。"


def _ctx(config: RunnableConfig) -> RunContext:
    try:
        return config["configurable"]["ctx"]
    except (KeyError, TypeError) as exc:
        raise RuntimeError("缺少 RunContext，请在 config.configurable.ctx 传入") from exc


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or block.get("content") or ""))
            else:
                parts.append(str(block))
        return "".join(parts)
    return str(content or "")


def _last_human_text(messages) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return _text(message.content).strip()
    return ""


def _looks_metric_question(text: str) -> bool:
    lower = text.casefold()
    return (
        any(word in lower for word in METRIC_HINTS)
        and any(word in lower for word in MEASURE_HINTS)
    )


def _candidate_for(metric: Metric) -> MetricCandidate:
    return MetricCandidate(
        metric_id=metric.id,
        name=metric.name,
        definition=metric.definition,
        difference=difference(metric),
        status=metric.status,
        owner=metric.owner,
        score=1.0,
    )


def _state(
    text: str,
    *,
    route: str,
    period: str = "last_month",
    assumed: bool = True,
    reason: str = "",
    candidates: list[MetricCandidate] | None = None,
    metric_id: str = "",
) -> dict:
    return {
        "semantic_route": route,
        "semantic_query": text,
        "semantic_period": period,
        "semantic_period_assumed": assumed,
        "semantic_refuse_reason": reason,
        "metric_candidates": [c.model_dump() for c in (candidates or [])],
        "metric_id": metric_id,
        "metric_result": {},
        "metric_error": "",
    }


def parse_period_with_history(text: str, ctx: RunContext, deps: Deps) -> tuple[str, bool, bool]:
    period, assumed, unsupported = parse_period(text)
    if unsupported:
        return period, assumed, True
    if not assumed:
        return period, False, False
    for turn in reversed(deps.memory.history(ctx)):
        found, history_assumed, history_unsupported = parse_period(turn.human)
        if history_unsupported:
            continue
        if not history_assumed:
            return found, False, False
    return "last_month", True, False


def semantic_gate(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    ctx = _ctx(config)
    text = _last_human_text(state["messages"])

    if not deps.settings.semantic_enabled:
        return _state(text, route="general")

    period, assumed, unsupported = parse_period_with_history(text, ctx, deps)
    if unsupported:
        return _state(
            text,
            route="none",
            period=period,
            assumed=assumed,
            reason=UNSUPPORTED_PERIOD_MESSAGE,
        )

    exact = deps.semantics.get(text.strip())
    if exact is not None:
        candidate = _candidate_for(exact)
        if exact.status != "certified":
            return _state(
                text,
                route="none",
                period=period,
                assumed=assumed,
                reason=f"{exact.id} 未认证，不能执行。",
                candidates=[candidate],
                metric_id=exact.id,
            )
        return _state(
            text,
            route="metric",
            period=period,
            assumed=assumed,
            candidates=[candidate],
            metric_id=exact.id,
        )

    candidates = deps.semantics.find(text)
    certified = [item for item in candidates if item.status == "certified"]

    if len(certified) == 1:
        return _state(
            text,
            route="metric",
            period=period,
            assumed=assumed,
            candidates=certified,
            metric_id=certified[0].metric_id,
        )
    if len(certified) > 1:
        return _state(
            text,
            route="ambiguous",
            period=period,
            assumed=assumed,
            candidates=certified,
        )
    if _looks_metric_question(text):
        return _state(
            text,
            route="none",
            period=period,
            assumed=assumed,
            reason="没有找到认证指标，不能直接给数。请换一个问法，或指定可用的指标。",
        )
    return _state(text, route="general", period=period, assumed=assumed)


def metric_query(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    ctx = _ctx(config)
    metric = deps.semantics.get(state["metric_id"])
    if metric is None or metric.status != "certified":
        return {"metric_error": "指标不存在或未认证。"}

    try:
        start, end = resolve_period(state["semantic_period"])
    except Exception as exc:  # noqa: BLE001
        return {"metric_error": str(exc)}

    params = {
        "tenant_id": ctx.tenant_id,
        "store_id": ctx.store_id,
        "start": start,
        "end": end,
    }
    try:
        rows, truncated = deps.semantics.runner.run(metric.sql, params)
    except RuntimeError as exc:
        if str(exc) == "no_database":
            return {"metric_error": "数据库不可用。"}
        return {"metric_error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"metric_error": str(exc)}

    result = {
        "metric_id": metric.id,
        "name": metric.name,
        "definition": metric.definition,
        "time_range": f"{start.isoformat()} ~ {end.isoformat()}",
        "rows": rows,
        "caveats": metric.caveats,
        "provenance": metric.provenance.model_dump(mode="json"),
        "scope": {"tenant_id": ctx.tenant_id, "store_id": ctx.store_id},
        "truncated": truncated,
    }
    return {
        "metric_result": result,
        "metric_error": "",
        "messages": [
            ToolMessage(
                content=json.dumps(result, ensure_ascii=False),
                tool_call_id=f"semantic-{uuid.uuid4().hex}",
                name="query_metric",
            )
        ],
    }


def answer_metric(state: AgentState, config: RunnableConfig, *, deps: Deps) -> dict:
    result = state["metric_result"]
    system = f"{SEMANTIC_ANSWER_PROMPT}\n\n{json.dumps(result, ensure_ascii=False)}"
    question = _last_human_text(state["messages"])
    try:
        ai = deps.model.invoke([SystemMessage(content=system), HumanMessage(content=question)])
    except Exception as exc:  # noqa: BLE001
        return {"messages": [AIMessage(content=f"回答生成失败：{exc}")]}
    return {"messages": [ai]}


def clarify(state: AgentState) -> dict:
    lines = [
        f"- {item['name']}（{item['metric_id']}）：{item['difference']}"
        for item in state["metric_candidates"]
    ]
    text = (
        "这个问题有多个认证口径，请选择一个：\n"
        + "\n".join(lines)
        + "\n请回复指标名称或 metric_id。"
    )
    return {"messages": [AIMessage(content=text)]}


def refuse(state: AgentState) -> dict:
    if state.get("metric_error"):
        text = f"查询失败：{state['metric_error']}"
    else:
        text = state.get("semantic_refuse_reason") or (
            "没有找到认证指标，不能直接给数。请换一个问法，或指定可用的指标。"
        )
    return {"messages": [AIMessage(content=text)]}


def route_semantic(state: AgentState) -> str:
    return state["semantic_route"]


def route_metric_result(state: AgentState) -> str:
    return "error" if state.get("metric_error") else "ok"
```

---

## 6. `graph/builder.py`

```python
from agent_app.graph.semantic import (
    answer_metric,
    clarify,
    metric_query,
    refuse,
    route_metric_result,
    route_semantic,
    semantic_gate,
)

g.add_node("semantic_gate", partial(semantic_gate, deps=deps))
g.add_node("metric_query", partial(metric_query, deps=deps))
g.add_node("answer", partial(answer_metric, deps=deps))
g.add_node("clarify", clarify)
g.add_node("refuse", refuse)

g.add_edge(START, "memory_gate")
g.add_edge("memory_gate", "semantic_gate")

g.add_conditional_edges(
    "semantic_gate",
    route_semantic,
    {
        "metric": "metric_query",
        "ambiguous": "clarify",
        "none": "refuse",
        "general": "agent",
    },
)

g.add_conditional_edges(
    "metric_query",
    route_metric_result,
    {"ok": "answer", "error": "refuse"},
)

g.add_edge("answer", END)
g.add_edge("clarify", END)
g.add_edge("refuse", END)
```

保留原有：

```python
g.add_conditional_edges("agent", should_continue, {"tools": "tools", "end": END})
g.add_edge("tools", "agent")
```

---

## 7. `container.py`

```python
tools = tuple(BUILTIN_TOOLS)      # calculator / now
tool_map = MappingProxyType({tool.name: tool for tool in tools})
```

删除：

```python
extra = build_semantic_tools(semantics)
tools = (*BUILTIN_TOOLS, *extra)
```

`Deps.semantics` 保留，供 gate / metric_query 使用。  
`build_semantic_tools` 保留给测试和 `scripts/demo_semantic.py`，但**不挂 agent**。

---

## 8. 系统提示词

`config.DEFAULT_SYSTEM_PROMPT` 删除：

```text
- 涉及收入、订单、用户等指标时：
  1. 先调 find_metric 查口径；
  2. 多个候选必须让用户选，禁止自行挑；
  3. 用户选定后用 query_metric，并带 metric_id；
  4. 回答必须说明用了哪个口径；
  5. 没有认证指标就明说，不要写 SQL 猜。
```

加一句：

```text
- 没有工具结果时不要编造数字；指标问题由系统按认证口径处理。
```

`answer` 节点使用自己的 `SEMANTIC_ANSWER_PROMPT`，不依赖全局提示词。

---

## 9. `__main__.py` / README

- `--verbose` 帮助文本：

```python
help="打印节点名（memory_gate、semantic_gate、metric_query、answer、agent、tools）"
```

- README 拓扑改成：

```
START → memory_gate → semantic_gate
                         ├─ metric    → metric_query → answer → END
                         ├─ ambiguous → clarify → END
                         ├─ none      → refuse → END
                         └─ general   → agent ⇄ tools → END
```

- README 语义层说明：

  - 指标问题由 `semantic_gate` 接管；
  - agent 只保留 `calculator` / `now`；
  - `find_metric` / `query_metric` 不再绑定给模型；
  - 口径卡片仍由 `answer.py` 追加；
  - `semantic_enabled=false` 时所有问题走 `general`。

- `语义层-能力边界.md` 更新：方案 A 已改图，agent 无指标工具；仍不保证 gate 分类 100%。

---

## 10. 测试

### 10.1 `tests/test_semantic_gate.py`

用 `build_deps` + `dataclasses.replace` 注入 FakeRunner：

```python
from dataclasses import replace
from langchain_core.messages import HumanMessage
from agent_app.config import Settings
from agent_app.container import build_deps
from agent_app.deps import RunContext
from agent_app.graph.semantic import semantic_gate
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer, SemanticLayer
from agent_app.semantic.registry import MetricRegistry
from agent_app.semantic.models import Metric, Provenance
```

覆盖：

| 输入 | 断言 |
| --- | --- |
| 上月收入多少 | `ambiguous`，4 个候选 |
| 签收收入 | `metric`，`revenue.signed` |
| 上月签收收入是多少 | `metric`，period=`last_month`，assumed=False |
| 本月签收收入 | `metric`，period=`this_month` |
| 营收 | `ambiguous`，2 个 |
| 利润是多少 | `none` |
| 去年收入 | `none`，reason 含“暂不支持” |
| revenue.signed | `metric` |
| draft 的 metric_id | `none` |
| 你好 | `general` |
| 怎么创建订单 | `general` |
| 12*(3+4) 等于多少 | `general` |
| semantic_enabled=False | `general` |
| 当前句无时段、历史有“本月” | period=`this_month` |

### 10.2 `tests/test_semantic_graph.py`

假模型：

```python
class FakeModel:
    def invoke(self, messages, config=None, **kwargs):
        return AIMessage(content="上月签收收入 7,800 元。")
    def bind_tools(self, tools, **kwargs):
        return self
```

用 `build_deps(settings, model=FakeModel())` + FakeRunner 注入，调 `build_react(deps)`：

- “签收收入” → 最终 AI 有 7,800；`messages` 里有合成 `ToolMessage(name="query_metric")`；`append_metric_card` 能追加卡片；
- “收入” → `clarify`，不出现数字；
- “利润是多少” → `refuse`；
- “你好” → `general`；
- `Deps.tool_map` 不含 `find_metric` / `query_metric`。

### 10.3 现有测试

- `test_find_metric.py` / `test_query_metric.py` 保留；
- `test_answer.py` 保留，可补一条合成 `ToolMessage` 用例；
- `test_semantic_context.py` 删除 `test_call_tools_injects_ctx`（find_metric 不再在 tool_map），保留 ContextVar 测试；
- `test_semantic_integration.py` 保留，新增 `metric_query` 集成时 monkeypatch `resolve_period` 固定 `2026-11-01 ~ 2026-12-01`，不要依赖系统日期。

### 10.4 日期固定

不要写：

```python
assert "2026-11-01 ~ 2026-12-01" in ...
```

除非测试里已经固定时间。  
推荐：

```python
monkeypatch.setattr(
    "agent_app.graph.semantic.resolve_period",
    lambda period: (date(2026, 11, 1), date(2026, 12, 1)),
)
```

---

## 11. 验收清单

- [ ] `Deps.tool_map` 只有 `calculator` / `now`
- [ ] agent 调不到 `find_metric` / `query_metric`
- [ ] “上月收入多少” → 4 个候选，不给数字
- [ ] “签收收入” → 7,800 + 口径卡片
- [ ] “利润是多少” → 拒答，不查库
- [ ] “去年收入” → 拒答，不先 `find`
- [ ] `revenue.draft` → 拒答，不掉 `general`
- [ ] “你好” → 普通 ReAct
- [ ] `semantic_enabled=false` → 所有问题走 general
- [ ] `metric_query` 失败走 `refuse`
- [ ] 合成 `ToolMessage` 能被 `answer.py` 追加卡片
- [ ] 图节点：`memory_gate / semantic_gate / metric_query / answer / clarify / refuse / agent / tools`
- [ ] `pytest -q` 全绿
- [ ] 有 PG 时 `pytest -m integration` 通过

---

## 12. 已知取舍

| 取舍 | 说明 |
| --- | --- |
| “签收收入是什么意思” | 会按单指标查数；本次不做 `describe`，后续再加 |
| “那上月呢？” | 只继承时段，不继承指标；首版会掉 general |
| gate 误判为 general | agent 没有指标工具，不会查错口径，但仍可能口头编数；靠提示词约束 |
| “第一个” | 不支持；要求回复指标名或 metric_id |
| 昨天 / 同比 | 直接拒答，不静默当上月 |
| 口径卡片 | 仍由 `answer.py` 追加；`metric_query` 合成 ToolMessage |
| 记忆 | `after_turn` 仍只存 Human + 最终 AI；ToolMessage 和卡片不进短期记忆 |

---

## 13. Cursor 执行顺序

1. `semantic/periods.py` 加 `parse_period`，补测试；
2. `graph/state.py` 加字段；
3. 新建 `graph/semantic.py`；
4. 改 `graph/builder.py`；
5. 改 `container.py`，移除 agent 的语义工具；
6. 改 `config.py` 系统提示词；
7. 改 `__main__.py` 帮助文本；
8. 新增/更新测试；
9. 更新 README / 能力边界；
10. 跑：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration
```

11. 输出修改摘要和测试结果。

---

## 14. 一句话

**先判 `semantic_enabled`、再判不支持时段、再判精确 ID 的认证状态、最后才 `find`；gate 定路由，metric_query 执行，answer 只表述，agent 不再拥有语义工具。**
