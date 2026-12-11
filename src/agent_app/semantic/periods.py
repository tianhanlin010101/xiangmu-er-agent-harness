"""把 period 枚举解析成左闭右开的日期区间。时区固定 Asia/Shanghai。"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("Asia/Shanghai")
PERIODS = ("last_month", "this_month", "last_7_days")
UNSUPPORTED_PERIOD_WORDS = (
    "昨天",
    "昨日",
    "本周",
    "上周",
    "同比",
    "环比",
    "今年",
    "去年",
    "近30天",
    "近三个月",
    "近一年",
)


def resolve_period(period: str, *, now: datetime | None = None) -> tuple[date, date]:
    """用途：服务端算时间窗。输入：period + 可选 now。输出：(start, end) 左闭右开。"""
    if period not in PERIODS:
        raise ValueError(f"不支持的 period：{period}")
    today = (now or datetime.now(ZONE)).astimezone(ZONE).date()
    first_this = today.replace(day=1)
    if period == "last_month":
        start = (first_this - timedelta(days=1)).replace(day=1)
        return start, first_this
    if period == "this_month":
        return first_this, today + timedelta(days=1)
    return today - timedelta(days=6), today + timedelta(days=1)


def parse_period(text: str) -> tuple[str, bool, bool]:
    """用途：从用户原话认时段。输入：问句。输出：(period, 是否默认, 是否不支持)。"""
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
