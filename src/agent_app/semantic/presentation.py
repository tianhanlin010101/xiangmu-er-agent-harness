"""指标展示的公共格式化。只拼文案，不查数、不碰图。"""

from __future__ import annotations

from agent_app.semantic.executor import ROW_LIMIT


def fmt_number(value) -> str:
    """用途：数字千分位。输入：单值。输出：展示字符串。"""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value.is_integer():
            return f"{int(value):,}"
        return f"{value:,.2f}"
    return str(value)


def result_line(rows) -> str:
    """空结果 / 单行 / 多行统一成一行。"""
    if not isinstance(rows, list) or not rows:
        return "无数据"
    if len(rows) == 1:
        row = rows[0]
        if isinstance(row, dict) and "value" in row:
            return fmt_number(row["value"])
        return "1 行"
    return f"共 {len(rows)} 行"


def caveats_text(caveats) -> str:
    if isinstance(caveats, str):
        return caveats.strip()
    if isinstance(caveats, list):
        return "；".join(str(item).strip() for item in caveats if str(item).strip())
    return ""


def source_text(provenance) -> str:
    if not isinstance(provenance, dict):
        return ""
    tables = provenance.get("source_tables") or []
    if isinstance(tables, list):
        table_text = "、".join(str(item) for item in tables if item)
    else:
        table_text = str(tables).strip()
    who = str(provenance.get("confirmed_by") or "").strip()
    if table_text and who:
        return f"{table_text}（{who} 确认）"
    if table_text:
        return table_text
    if who:
        return f"{who} 确认"
    return ""


def truncated_text(truncated, row_limit: int = ROW_LIMIT) -> str:
    if truncated:
        return f"结果已截断（最多 {row_limit} 行）"
    return ""


def metric_fields(result: dict) -> list[tuple[str, str]]:
    """返回 [(标签, 值), ...]，空值不插入；结果行始终有。"""
    fields: list[tuple[str, str]] = []
    metric_id = str(result.get("metric_id") or "").strip()
    name = str(result.get("name") or "").strip()
    if name and metric_id:
        fields.append(("指标", f"{name}（{metric_id}）"))
    elif metric_id:
        fields.append(("指标", metric_id))
    elif name:
        fields.append(("指标", name))

    fields.append(("结果", result_line(result.get("rows"))))

    definition = str(result.get("definition") or "").strip()
    if definition:
        fields.append(("定义", definition))
    time_range = str(result.get("time_range") or "").strip()
    if time_range:
        fields.append(("时间", time_range))
    note = caveats_text(result.get("caveats"))
    if note:
        fields.append(("注意", note))
    source = source_text(result.get("provenance"))
    if source:
        fields.append(("来源", source))
    warning = truncated_text(result.get("truncated"))
    if warning:
        fields.append(("警告", warning))
    return fields


def render_metric_block(result: dict) -> str:
    """正文口径块：口径：... + 结果/定义/时间/注意/来源/警告。"""
    lines: list[str] = []
    for index, (label, value) in enumerate(metric_fields(result)):
        if index == 0 and label == "指标":
            lines.append(f"口径：{value}")
        else:
            lines.append(f"{label}：{value}")
    return "\n".join(lines)


def metric_fields_in_text(text: str, result: dict) -> bool:
    """正文是否已含 ID/定义/时间/结果/截断提示。缺一则不算写全。"""
    metric_id = str(result.get("metric_id") or "")
    if not metric_id or metric_id not in text:
        return False
    definition = str(result.get("definition") or "").strip()
    if definition and definition not in text:
        return False
    time_range = str(result.get("time_range") or "").strip()
    if time_range and time_range not in text:
        return False
    value = result_line(result.get("rows"))
    if value and value not in text:
        return False
    warning = truncated_text(result.get("truncated"))
    if warning and warning not in text:
        return False
    return True
