"""SKU/订单详情 TTL 缓存。报表不走这里。"""

import time
from typing import Any


class Cache:
    def __init__(self) -> None:
        self._store: dict[str, tuple[float, Any]] = {}

    def get(self, key: str):
        item = self._store.get(key)
        if item is None:
            return None
        expires_at, value = item
        if expires_at < time.monotonic():
            self._store.pop(key, None)
            return None
        return value

    def set(self, key: str, value: Any, ttl: int = 60) -> None:
        self._store[key] = (time.monotonic() + ttl, value)
