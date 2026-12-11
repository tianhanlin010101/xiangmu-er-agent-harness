from agent_app.config import Settings
from agent_app.semantic.executor import FakeRunner
from agent_app.semantic.layer import build_semantic_layer


def _layer():
    settings = Settings(
        llm_api_key="sk-test",
        semantic_enabled=True,
        postgres_dsn="",
    )
    return build_semantic_layer(settings, runner=FakeRunner())


def test_income_has_four_candidates() -> None:
    candidates = _layer().find("收入")
    ids = {item.metric_id for item in candidates}
    assert len(candidates) == 4
    assert ids == {
        "revenue.gmv",
        "revenue.signed",
        "revenue.confirmed",
        "revenue.cash",
    }
    assert all(item.difference for item in candidates)


def test_signed_is_unique() -> None:
    candidates = _layer().find("签收收入")
    assert len(candidates) == 1
    assert candidates[0].metric_id == "revenue.signed"


def test_profit_misses() -> None:
    assert _layer().find("利润") == []


def test_full_sentence() -> None:
    candidates = _layer().find("上月签收收入是多少")
    assert len(candidates) == 1
    assert candidates[0].metric_id == "revenue.signed"


def test_sentence_with_income() -> None:
    assert len(_layer().find("帮我看一下11月的收入")) == 4


def test_yingshou_ranks_signed_first() -> None:
    candidates = _layer().find("营收")
    ids = [item.metric_id for item in candidates]
    assert ids[0] == "revenue.signed"
    assert "revenue.confirmed" in ids
    assert candidates[0].score == 1.0
