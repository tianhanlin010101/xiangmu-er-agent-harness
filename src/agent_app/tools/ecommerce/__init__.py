"""电商只读工具组。"""

from langchain_core.tools import BaseTool

from agent_app.tools.ecommerce.knowledge import policy_search
from agent_app.tools.ecommerce.order import logistics_track, order_query
from agent_app.tools.ecommerce.report import conversion_funnel, sales_report
from agent_app.tools.ecommerce.sku import sku_detail, stock_query

READ_TOOLSETS: dict[str, tuple[BaseTool, ...]] = {
    "order": (order_query, logistics_track),
    "sku": (sku_detail, stock_query),
    "report": (sales_report, conversion_funnel),
    "knowledge": (policy_search,),
}

__all__ = [
    "READ_TOOLSETS",
    "order_query",
    "logistics_track",
    "sku_detail",
    "stock_query",
    "sales_report",
    "conversion_funnel",
    "policy_search",
]
