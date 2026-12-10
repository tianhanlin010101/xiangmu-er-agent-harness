"""结构化 JSON 日志。不落全量 prompt。"""

import hashlib
import json
import logging
import sys
import time
from typing import Any

_LOGGER = logging.getLogger("agent_app")
if not _LOGGER.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    _LOGGER.addHandler(handler)
    _LOGGER.setLevel(logging.INFO)
    _LOGGER.propagate = False


def prompt_fingerprint(text: str) -> dict[str, Any]:
    encoded = text.encode("utf-8")
    return {"prompt_sha256": hashlib.sha256(encoded).hexdigest()[:16], "prompt_chars": len(text)}


def log_event(level: str = "info", **fields: Any) -> None:
    payload = {"ts": int(time.time() * 1000), "level": level, **fields}
    line = json.dumps(payload, ensure_ascii=False, default=str)
    if level == "error":
        _LOGGER.error(line)
    else:
        _LOGGER.info(line)
