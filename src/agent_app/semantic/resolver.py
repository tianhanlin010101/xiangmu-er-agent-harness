"""别名匹配与口径差异文案。"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

from agent_app.semantic.models import Metric, MetricCandidate

SCOPE_LABEL = {
    "created": "已创建",
    "paid": "已支付",
    "shipped": "已发货",
    "signed": "已签收",
    "confirmed": "已确认",
}
TIME_LABEL = {
    "created_at": "下单时间",
    "paid_at": "支付时间",
    "shipped_at": "发货时间",
    "signed_at": "签收时间",
    "confirmed_at": "财务确认时间",
    "cash_received_at": "到账时间",
}
REFUND_LABEL = {
    "deduct": "扣退款",
    "ignore": "不扣退款",
    "proportional": "按比例扣退款",
}


def _norm(text: str) -> str:
    return re.sub(r"[\s\-_/，。、,.:;]+", "", text.casefold())


def difference(metric: Metric) -> str:
    """用途：结构化字段拼差异。输入：Metric。输出：一行中文。"""
    parts = [
        SCOPE_LABEL.get(metric.order_scope, metric.order_scope),
        TIME_LABEL.get(metric.time_field, metric.time_field),
        REFUND_LABEL.get(metric.refund_policy, metric.refund_policy),
        "含运费" if metric.includes_shipping else "不含运费",
    ]
    return "；".join(parts)


def find_metrics(metrics: list[Metric], text: str, *, limit: int = 5) -> list[MetricCandidate]:
    """用途：按名称/别名找指标。输入：全部指标 + 用户原话（可含整句）。输出：最多 5 条，按分倒序。

    有精确命中时：精确 1.0，外加「用户词是别名子串」0.8（营收 → 签收收入，确认营收其次）。
    无精确命中时：在问句里取最长命中别名（上月签收收入是多少 → 只留签收，不把「收入」扩成四个）。
    """
    query = _norm(text)
    if not query:
        return []
    exact: dict[str, Metric] = {}
    query_in_alias: dict[str, Metric] = {}
    alias_in_query: dict[str, tuple[Metric, int]] = {}
    fuzzy: dict[str, tuple[float, Metric]] = {}
    for metric in metrics:
        longest_inside = 0
        best_fuzzy = 0.0
        for name in (metric.name, *metric.aliases):
            n = _norm(name)
            if not n:
                continue
            if n == query:
                exact[metric.id] = metric
            elif query in n:
                query_in_alias[metric.id] = metric
            elif n in query:
                if len(n) > longest_inside:
                    longest_inside = len(n)
            else:
                ratio = SequenceMatcher(None, query, n).ratio()
                if ratio >= 0.75 and abs(len(query) - len(n)) <= 2:
                    best_fuzzy = max(best_fuzzy, 0.6 + 0.2 * ratio)
        if longest_inside:
            alias_in_query[metric.id] = (metric, longest_inside)
        if best_fuzzy:
            fuzzy[metric.id] = (best_fuzzy, metric)
    scored: dict[str, tuple[float, Metric]] = {}
    if exact:
        for metric in exact.values():
            scored[metric.id] = (1.0, metric)
        for metric in query_in_alias.values():
            scored.setdefault(metric.id, (0.8, metric))
    else:
        if alias_in_query:
            max_len = max(length for _, length in alias_in_query.values())
            for metric, length in alias_in_query.values():
                if length == max_len:
                    scored[metric.id] = (0.9, metric)
        for metric in query_in_alias.values():
            scored.setdefault(metric.id, (0.8, metric))
        for metric_id, (score, metric) in fuzzy.items():
            scored.setdefault(metric_id, (score, metric))
    ordered = sorted(scored.values(), key=lambda item: (-item[0], item[1].id))
    out: list[MetricCandidate] = []
    for score, metric in ordered[:limit]:
        out.append(
            MetricCandidate(
                metric_id=metric.id,
                name=metric.name,
                definition=metric.definition,
                difference=difference(metric),
                status=metric.status,
                owner=metric.owner,
                score=round(score, 3),
            )
        )
    return out
