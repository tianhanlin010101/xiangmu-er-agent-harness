from datetime import date, datetime
from zoneinfo import ZoneInfo

from agent_app.semantic.periods import parse_period, resolve_period

PIN = datetime(2026, 12, 11, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_parse_last_month() -> None:
    period, assumed, unsupported = parse_period("上月签收收入是多少")
    assert period == "last_month"
    assert assumed is False
    assert unsupported is False


def test_parse_this_month() -> None:
    period, assumed, unsupported = parse_period("本月收入")
    assert period == "this_month"
    assert assumed is False
    assert unsupported is False


def test_parse_last_7_days_strips_spaces() -> None:
    period, assumed, unsupported = parse_period("最近 7 天")
    assert period == "last_7_days"
    assert assumed is False
    assert unsupported is False


def test_parse_default_last_month() -> None:
    period, assumed, unsupported = parse_period("签收收入")
    assert period == "last_month"
    assert assumed is True
    assert unsupported is False


def test_parse_unsupported_year() -> None:
    period, assumed, unsupported = parse_period("去年收入")
    assert unsupported is True
    assert assumed is True


def test_resolve_last_month_pinned() -> None:
    start, end = resolve_period("last_month", now=PIN)
    assert start == date(2026, 11, 1)
    assert end == date(2026, 12, 1)
