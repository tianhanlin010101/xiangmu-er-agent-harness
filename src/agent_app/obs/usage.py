"""从模型消息里取出 token 用量。"""


def extract_usage(message) -> dict[str, int]:
    meta = getattr(message, "usage_metadata", None) or {}
    if not meta and getattr(message, "response_metadata", None):
        meta = (message.response_metadata or {}).get("token_usage") or {}
    if not isinstance(meta, dict):
        return {}
    input_tokens = meta.get("input_tokens") or meta.get("prompt_tokens") or 0
    output_tokens = meta.get("output_tokens") or meta.get("completion_tokens") or 0
    total = meta.get("total_tokens") or (input_tokens + output_tokens)
    if not total:
        return {}
    return {
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "total_tokens": int(total),
    }
