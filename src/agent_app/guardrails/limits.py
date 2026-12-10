"""参数限额。超限直接拒绝，不查库。"""

from agent_app.config import Settings

_MAX_DAYS = 90


def check_tool_args(tool_name: str, args: dict, settings: Settings) -> str | None:
    if "limit" in args and args["limit"] is not None:
        try:
            limit = int(args["limit"])
        except (TypeError, ValueError):
            return "错误：limit 必须是整数"
        if limit > settings.db_max_rows:
            return f"错误：limit 超过行数上限 {settings.db_max_rows}"
        if limit < 1:
            return "错误：limit 必须 >= 1"
    if "days" in args and args["days"] is not None:
        try:
            days = int(args["days"])
        except (TypeError, ValueError):
            return "错误：days 必须是整数"
        if days > _MAX_DAYS:
            return f"错误：查询天数不能超过 {_MAX_DAYS}"
        if days < 1:
            return "错误：days 必须 >= 1"
    if "threshold" in args and args["threshold"] is not None:
        try:
            threshold = int(args["threshold"])
        except (TypeError, ValueError):
            return "错误：threshold 必须是整数"
        if threshold < 0:
            return "错误：threshold 不能为负"
    if "top_k" in args and args["top_k"] is not None:
        try:
            top_k = int(args["top_k"])
        except (TypeError, ValueError):
            return "错误：top_k 必须是整数"
        if top_k > settings.tool_result_max_items:
            return f"错误：top_k 超过上限 {settings.tool_result_max_items}"
    pct = args.get("price_change_pct")
    if pct is not None:
        try:
            value = float(pct)
        except (TypeError, ValueError):
            return "错误：改价幅度必须是数字"
        if abs(value) > settings.price_change_max_pct:
            return f"错误：改价幅度超过上限 {settings.price_change_max_pct}%"
    return None


def truncate_items(items: list, settings: Settings) -> tuple[list, bool, int]:
    total = len(items)
    cap = min(settings.tool_result_max_items, settings.db_max_rows)
    if total > cap:
        return items[:cap], True, total
    return items, False, total
