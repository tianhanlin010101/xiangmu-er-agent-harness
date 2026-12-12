from agent_app.semantic.executor import ROW_LIMIT
from agent_app.semantic.presentation import (
    caveats_text,
    fmt_number,
    metric_fields,
    metric_fields_in_text,
    render_metric_block,
    result_line,
    source_text,
    truncated_text,
)


RESULT = {
    "metric_id": "revenue.signed",
    "name": "签收收入",
    "definition": "已签收订单的商品金额，扣除退款，不含运费和税",
    "time_range": "2026-11-01 ~ 2026-12-01",
    "rows": [{"month": "2026-11-01", "value": 7800}],
    "caveats": ["退款按原单扣减"],
    "provenance": {
        "source_tables": ["semantic_demo.order_item_fact"],
        "confirmed_by": "finance_owner",
    },
    "truncated": False,
}


def test_fmt_number_int() -> None:
    assert fmt_number(7800) == "7,800"


def test_fmt_number_float() -> None:
    assert fmt_number(12.5) == "12.50"
    assert fmt_number(12.0) == "12"


def test_fmt_number_bool() -> None:
    assert fmt_number(True) == "True"


def test_result_line_empty() -> None:
    assert result_line([]) == "无数据"
    assert result_line(None) == "无数据"


def test_result_line_single_value() -> None:
    assert result_line([{"value": 7800}]) == "7,800"


def test_result_line_single_no_value() -> None:
    assert result_line([{"month": "2026-11-01"}]) == "1 行"


def test_result_line_multi() -> None:
    assert result_line([{"value": 1}, {"value": 2}]) == "共 2 行"


def test_caveats_text() -> None:
    assert caveats_text(["退款按原单扣减", "不含运费"]) == "退款按原单扣减；不含运费"
    assert caveats_text("单独一句") == "单独一句"
    assert caveats_text([]) == ""
    assert caveats_text(None) == ""


def test_source_text() -> None:
    assert (
        source_text(
            {
                "source_tables": ["semantic_demo.order_item_fact"],
                "confirmed_by": "finance_owner",
            }
        )
        == "semantic_demo.order_item_fact（finance_owner 确认）"
    )
    assert source_text({"source_tables": ["t"]}) == "t"
    assert source_text({"confirmed_by": "owner"}) == "owner 确认"
    assert source_text(None) == ""


def test_truncated_text() -> None:
    assert truncated_text(True) == f"结果已截断（最多 {ROW_LIMIT} 行）"
    assert truncated_text(False) == ""
    assert truncated_text(True, row_limit=10) == "结果已截断（最多 10 行）"


def test_metric_fields_order() -> None:
    labels = [item[0] for item in metric_fields({**RESULT, "truncated": True})]
    assert labels == ["指标", "结果", "定义", "时间", "注意", "来源", "警告"]


def test_metric_fields_empty_result() -> None:
    fields = dict(metric_fields({**RESULT, "rows": []}))
    assert fields["结果"] == "无数据"
    assert "警告" not in fields


def test_render_metric_block() -> None:
    text = render_metric_block(RESULT)
    assert text.startswith("口径：签收收入（revenue.signed）")
    assert "结果：7,800" in text
    assert "定义：已签收订单的商品金额" in text
    assert "时间：2026-11-01 ~ 2026-12-01" in text
    assert "注意：退款按原单扣减" in text
    assert "来源：semantic_demo.order_item_fact（finance_owner 确认）" in text
    assert "警告：" not in text


def test_render_metric_block_truncated_and_empty() -> None:
    text = render_metric_block({**RESULT, "rows": [], "truncated": True})
    assert "结果：无数据" in text
    assert f"警告：结果已截断（最多 {ROW_LIMIT} 行）" in text


def test_metric_fields_in_text_requires_truncated() -> None:
    complete = (
        "口径：签收收入（revenue.signed）\n"
        "结果：7,800\n"
        "定义：已签收订单的商品金额，扣除退款，不含运费和税\n"
        "时间：2026-11-01 ~ 2026-12-01"
    )
    assert metric_fields_in_text(complete, RESULT) is True
    assert metric_fields_in_text(complete, {**RESULT, "truncated": True}) is False
    assert (
        metric_fields_in_text(
            complete + f"\n警告：结果已截断（最多 {ROW_LIMIT} 行）",
            {**RESULT, "truncated": True},
        )
        is True
    )
