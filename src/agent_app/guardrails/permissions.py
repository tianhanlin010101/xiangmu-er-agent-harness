"""工具权限映射。默认拒绝。"""

TOOL_PERMISSIONS: dict[str, str] = {
    "order_query": "order:read",
    "logistics_track": "order:read",
    "sku_detail": "sku:read",
    "stock_query": "sku:read",
    "sales_report": "report:read",
    "conversion_funnel": "report:read",
    "policy_search": "knowledge:read",
    "calculator": "builtin:use",
    "now": "builtin:use",
}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "客服": frozenset({"order:read", "knowledge:read", "builtin:use"}),
    "运营": frozenset(
        {"order:read", "sku:read", "report:read", "knowledge:read", "builtin:use"}
    ),
    "管理员": frozenset(
        {
            "order:read",
            "sku:read",
            "report:read",
            "knowledge:read",
            "sku:write",
            "builtin:use",
        }
    ),
}


def permissions_for(role: str) -> frozenset[str]:
    return ROLE_PERMISSIONS.get(role, frozenset())


def required_permission(tool_name: str) -> str | None:
    return TOOL_PERMISSIONS.get(tool_name)


def has_permission(permissions: frozenset[str], tool_name: str) -> bool:
    need = required_permission(tool_name)
    if need is None:
        return False
    return need in permissions
