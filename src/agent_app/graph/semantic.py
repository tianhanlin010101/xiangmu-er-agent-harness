"""语义硬路由节点：gate / metric_query / answer / clarify / wait_choice / apply_choice / refuse。

用途：指标问题不经过 agent 工具。输入：最后一条 HumanMessage + RunContext。
输出：路由字段；查数时追加 query_metric 的 ToolMessage，供口径卡片识别。
"""

from __future__ import annotations

import json
import uuid

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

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
    "收入",
    "营收",
    "gmv",
    "回款",
    "利润",
    "毛利",
    "净利",
    "客单价",
    "转化率",
    "退款",
    "金额",
    "订单量",
    "销售额",
    "用户数",
)
MEASURE_HINTS = ("多少", "几", "同比", "环比", "趋势", "统计", "指标", "数据", "查", "算")
UNSUPPORTED_PERIOD_MESSAGE = "暂不支持该时间口径，目前只支持上月、本月、近 7 天。"
CANCEL_CHOICES = {"/cancel", "取消", "cancel"}
FIRST_CHOICES = {"第一个", "第1个", "第一项"}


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


def _fmt_number(value) -> str:
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.2f}"
    return str(value)


def _result_line(result: dict) -> str:
    rows = result.get("rows")
    if not isinstance(rows, list) or not rows:
        return "无数据"
    if len(rows) == 1:
        row = rows[0]
        if isinstance(row, dict) and "value" in row:
            return _fmt_number(row["value"])
        return "1 行"
    return f"共 {len(rows)} 行"


def _metric_block(result: dict) -> str:
    """用途：把认证口径钉成固定几行。输入：metric_result。输出：不含项目符号的纯文本。"""
    metric_id = str(result.get("metric_id") or "")
    name = str(result.get("name") or metric_id)
    definition = str(result.get("definition") or "")
    time_range = str(result.get("time_range") or "")
    lines = [
        f"口径：{name}（{metric_id}）",
        f"结果：{_result_line(result)}",
        f"定义：{definition}",
    ]
    if time_range:
        lines.append(f"时间：{time_range}")
    caveats = result.get("caveats")
    if isinstance(caveats, list):
        note = "；".join(str(item).strip() for item in caveats if str(item).strip())
        if note:
            lines.append(f"注意：{note}")
    provenance = result.get("provenance")
    if isinstance(provenance, dict):
        tables = provenance.get("source_tables") or []
        if isinstance(tables, list):
            table_text = "、".join(str(item) for item in tables if item)
        else:
            table_text = str(tables).strip()
        who = str(provenance.get("confirmed_by") or "").strip()
        if table_text and who:
            lines.append(f"来源：{table_text}（{who} 确认）")
        elif table_text:
            lines.append(f"来源：{table_text}")
        elif who:
            lines.append(f"来源：{who} 确认")
    return "\n".join(lines)


def _already_complete(text: str, result: dict) -> bool:
    metric_id = str(result.get("metric_id") or "")
    definition = str(result.get("definition") or "")
    time_range = str(result.get("time_range") or "")
    value = _result_line(result)
    if not metric_id or metric_id not in text:
        return False
    if definition and definition not in text:
        return False
    if time_range and time_range not in text:
        return False
    if value and value not in text:
        return False
    return True


def _with_metric_block(text: str, result: dict) -> str:
    """用途：正文缺口径或结果时追加标准块。输入：模型原文 + metric_result。输出：保证含 ID/定义/时间/结果。"""
    if _already_complete(text, result):
        return text
    block = _metric_block(result)
    return f"{text.rstrip()}\n\n{block}".strip()


def _last_human_text(messages) -> str:
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return _text(message.content).strip()
    return ""


def _looks_metric_question(text: str) -> bool:
    lower = text.casefold()
    return any(word in lower for word in METRIC_HINTS) and any(
        word in lower for word in MEASURE_HINTS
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
        "metric_candidates": [item.model_dump() for item in (candidates or [])],
        "metric_id": metric_id,
        "metric_result": {},
        "metric_error": "",
    }


def parse_period_with_history(text: str, ctx: RunContext, deps: Deps) -> tuple[str, bool, bool]:
    """用途：当前句优先，否则回看短期窗口里最近带时段的问句。"""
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
    """用途：判定路由。输入：最后一条人类问句。输出：semantic_route 及候选。"""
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
    """用途：执行认证 SQL。输入：metric_id + period + ctx。输出：metric_result 或 metric_error。"""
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
    """用途：模型把话说顺，代码把认证口径和结果钉进 AIMessage。输入：metric_result。输出：一条 AIMessage。"""
    result = state.get("metric_result") or {}
    system = f"{SEMANTIC_ANSWER_PROMPT}\n\n{json.dumps(result, ensure_ascii=False)}"
    question = _last_human_text(state["messages"])
    try:
        ai = deps.model.invoke([SystemMessage(content=system), HumanMessage(content=question)])
        text = _with_metric_block(_text(getattr(ai, "content", "")), result)
    except Exception as exc:  # noqa: BLE001
        text = _with_metric_block(f"查询已完成，但回答生成失败：{exc}", result)
    return {"messages": [AIMessage(content=text)]}


def clarify(state: AgentState) -> dict:
    """用途：多口径时列出差异。输入：metric_candidates。输出：一条 AIMessage。不调模型、不查数。"""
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


def wait_choice(state: AgentState) -> dict:
    """用途：澄清后停下等人选。输入：metric_candidates。输出：pending_choice。不写 HumanMessage。"""
    options = [
        {
            "index": index + 1,
            "metric_id": item["metric_id"],
            "name": item["name"],
            "difference": item["difference"],
        }
        for index, item in enumerate(state["metric_candidates"])
    ]
    choice = interrupt(
        {
            "type": "metric_choice",
            "question": "检测到多个认证口径，请选择一个：",
            "options": options,
        }
    )
    return {"pending_choice": "" if choice is None else str(choice)}


def apply_choice(state: AgentState, *, deps: Deps) -> dict:
    """用途：在当前候选里匹配 pending_choice。输入：state。输出：semantic_route / metric_id。不改时段。"""
    choice = str(state.get("pending_choice") or "").strip()
    candidates = list(state.get("metric_candidates") or [])

    def none(reason: str) -> dict:
        return {
            "semantic_route": "none",
            "semantic_refuse_reason": reason,
            "pending_choice": "",
        }

    def metric(metric_id: str) -> dict:
        return {
            "semantic_route": "metric",
            "metric_id": metric_id,
            "semantic_refuse_reason": "",
            "pending_choice": "",
        }

    def ambiguous(items: list[dict]) -> dict:
        return {
            "semantic_route": "ambiguous",
            "metric_candidates": items,
            "metric_id": "",
            "semantic_refuse_reason": "",
            "pending_choice": "",
        }

    if not choice:
        return none("没有收到选择，请重新提问并指定指标名称或 metric_id。")
    if choice.casefold() in CANCEL_CHOICES:
        return none("已取消选择，没有查询。")
    if choice.isdigit():
        index = int(choice) - 1
        if 0 <= index < len(candidates):
            return metric(candidates[index]["metric_id"])
        return none("选择序号超出范围。")
    if choice in FIRST_CHOICES:
        if candidates:
            return metric(candidates[0]["metric_id"])
        return none("当前没有可选口径。")
    for item in candidates:
        if choice in {item["metric_id"], item["name"]}:
            return metric(item["metric_id"])
    allowed = {item["metric_id"] for item in candidates}
    matches = [
        item
        for item in deps.semantics.find(choice)
        if item.status == "certified" and item.metric_id in allowed
    ]
    if len(matches) == 1:
        return metric(matches[0].metric_id)
    if len(matches) > 1:
        return ambiguous([item.model_dump() for item in matches])
    return none("没有在候选口径中匹配到认证指标，请重新提问。")


def route_after_clarify(state: AgentState, *, deps: Deps) -> str:
    if deps.settings.interrupt_enabled and deps.checkpointer is not None:
        return "wait"
    return "end"


def route_apply(state: AgentState) -> str:
    return state["semantic_route"]


def refuse(state: AgentState) -> dict:
    """用途：无认证指标或查询失败。输入：metric_error / semantic_refuse_reason。输出：一条 AIMessage。"""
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
