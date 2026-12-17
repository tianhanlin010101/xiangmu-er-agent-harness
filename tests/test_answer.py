import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_app.answer import CARD_LIMIT, append_metric_card, query_metric_payloads
from agent_app.config import Settings
from agent_app.semantic.executor import ROW_LIMIT, FakeRunner
from agent_app.semantic.layer import build_semantic_layer

ANSWER = "上月签收收入 7,800 元。"


def _semantics():
    settings = Settings(llm_api_key="sk-test", postgres_dsn="")
    return build_semantic_layer(settings, runner=FakeRunner())


def _payload(**overrides) -> dict:
    data = {
        "metric_id": "revenue.signed",
        "definition": "已签收订单的商品金额，扣除退款，不含运费和税",
        "time_range": "2026-11-01 ~ 2026-12-01",
        "rows": [{"month": "2026-11-01", "value": 7800}],
        "sql": "select sum(item_amount) as value from semantic_demo.order_item_fact",
        "caveats": ["退款按原单扣减"],
        "provenance": {
            "source_tables": ["semantic_demo.order_item_fact"],
            "confirmed_by": "finance_owner",
        },
        "truncated": False,
    }
    data.update(overrides)
    return data


def _turn(*contents, names: list[str] | None = None) -> list:
    names = names or ["query_metric"] * len(contents)
    calls = []
    tools = []
    for index, content in enumerate(contents):
        call_id = f"c{index}"
        name = names[index]
        calls.append({"name": name, "id": call_id, "args": {}})
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        tools.append(ToolMessage(content=content, tool_call_id=call_id, name=name))
    return [
        HumanMessage(content="上月签收收入"),
        AIMessage(content="", tool_calls=calls),
        *tools,
        AIMessage(content=ANSWER),
    ]


def test_no_query_metric_keeps_answer() -> None:
    messages = [
        HumanMessage(content="1+1"),
        AIMessage(content="2"),
    ]
    assert append_metric_card(ANSWER, messages) == ANSWER
    assert query_metric_payloads(messages) == []


def test_one_success_renders_card() -> None:
    messages = _turn(_payload())
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert text.startswith(ANSWER)
    assert "—— 口径信息 ——" in text
    assert "签收收入（revenue.signed）" in text
    assert "结果：7,800" in text
    assert "已签收订单的商品金额" in text
    assert "2026-11-01 ~ 2026-12-01" in text
    assert "semantic_demo.order_item_fact（finance_owner 确认）" in text
    assert "退款按原单扣减" in text
    assert "select sum" not in text.lower()


def test_error_payload_skipped() -> None:
    messages = _turn({"error": "no_database", "message": "未配置或连不上数据库"})
    assert append_metric_card(ANSWER, messages) == ANSWER


def test_duplicate_metric_and_range_deduped() -> None:
    messages = _turn(_payload(), _payload())
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert text.count("revenue.signed") == 1


def test_two_metrics_two_cards() -> None:
    cash = _payload(
        metric_id="revenue.cash",
        definition="已到账金额，含运费，扣退款",
        rows=[{"month": "2026-11-01", "value": 6730}],
    )
    messages = _turn(_payload(), cash)
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "revenue.signed" in text
    assert "revenue.cash" in text
    assert "回款" in text


def test_non_json_skipped() -> None:
    messages = _turn("这不是 JSON")
    assert append_metric_card(ANSWER, messages) == ANSWER


def test_truncated_hint() -> None:
    messages = _turn(_payload(truncated=True))
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert f"结果已截断（最多 {ROW_LIMIT} 行）" in text
    assert "警告：结果已截断" in text


def test_empty_rows_shows_no_data() -> None:
    messages = _turn(_payload(rows=[]))
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "结果：无数据" in text


def test_more_than_limit_mentions_extra() -> None:
    payloads = [
        _payload(metric_id=f"metric.{index}", time_range=f"t{index}")
        for index in range(CARD_LIMIT + 2)
    ]
    messages = _turn(*payloads)
    text = append_metric_card(ANSWER, messages)
    assert "另有 2 条未展示" in text
    assert text.count("- 指标：") == CARD_LIMIT


def test_empty_name_uses_tool_call_id() -> None:
    payload = _payload()
    messages = [
        HumanMessage(content="上月签收收入"),
        AIMessage(
            content="",
            tool_calls=[{"name": "query_metric", "id": "c1", "args": {}}],
        ),
        ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_id="c1",
            name="",
        ),
        AIMessage(content=ANSWER),
    ]
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "revenue.signed" in text


def test_does_not_mutate_messages() -> None:
    messages = _turn(_payload())
    snapshot = list(messages)
    append_metric_card(ANSWER, messages, semantics=_semantics())
    assert messages == snapshot


def test_card_is_gbk_encodable() -> None:
    messages = _turn(_payload())
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "•" not in text
    text.encode("gbk")


def test_previous_turn_payload_ignored() -> None:
    previous = _turn(_payload())
    current = [
        HumanMessage(content="这一轮普通问题"),
        AIMessage(content="普通回答"),
    ]
    assert query_metric_payloads(previous + current) == []


def test_current_turn_payload_still_found() -> None:
    previous = _turn(_payload())
    current = _turn(
        _payload(metric_id="revenue.cash", time_range="2026-11-01 ~ 2026-12-01")
    )
    payloads = query_metric_payloads(previous + current)
    assert len(payloads) == 1
    assert payloads[0]["metric_id"] == "revenue.cash"


def test_multi_row_does_not_show_first_value() -> None:
    messages = _turn(
        _payload(rows=[{"value": 1}, {"value": 2}, {"value": 3}])
    )
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "结果：共 3 行" in text
    assert "结果：1" not in text


def test_answer_card_flag_default_true() -> None:
    settings = Settings(llm_api_key="sk-test", postgres_dsn="")
    assert settings.answer_card_enabled is True


def test_answer_card_flag_can_disable() -> None:
    settings = Settings(
        llm_api_key="sk-test",
        postgres_dsn="",
        answer_card_enabled=False,
    )
    assert settings.answer_card_enabled is False


def test_card_skips_when_answer_has_definition() -> None:
    payload = _payload()
    answer = (
        "上月签收收入 7,800 元。\n"
        "口径：签收收入（revenue.signed）\n"
        "结果：7,800\n"
        "定义：已签收订单的商品金额，扣除退款，不含运费和税\n"
        "时间：2026-11-01 ~ 2026-12-01"
    )
    messages = _turn(payload)
    assert append_metric_card(answer, messages, semantics=_semantics()) == answer


def test_synthetic_query_metric_tool_message() -> None:
    messages = [
        HumanMessage(content="签收收入"),
        ToolMessage(
            content=json.dumps(_payload(), ensure_ascii=False),
            tool_call_id="semantic-abc",
            name="query_metric",
        ),
        AIMessage(content=ANSWER),
    ]
    text = append_metric_card(ANSWER, messages, semantics=_semantics())
    assert "revenue.signed" in text
    assert "—— 口径信息 ——" in text
