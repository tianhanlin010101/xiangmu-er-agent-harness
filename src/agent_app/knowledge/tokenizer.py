"""jieba 分词：索引拼空格，查询出词表。停用词在 Python 侧去掉。"""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path

from agent_app.config import Settings

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DICT = PROJECT_ROOT / "knowledge" / "fts_dict.txt"

STOPWORDS = frozenset(
    "的 了 是 在 和 与 或 及 就 都 也 很 吗 呢 什么 怎么 如何 多久 是否 可以".split()
)
_TOKEN_RE = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9]+$")

_configured_key: str | None = None


def resolve_dict_path(settings: Settings | None = None) -> Path | None:
    """用途：自定义词典优先，否则用仓库里的 knowledge/fts_dict.txt（存在才加载）。"""
    if settings is not None and settings.fts_user_dict.strip():
        path = Path(settings.fts_user_dict.strip())
        return path if path.is_file() else None
    return DEFAULT_DICT if DEFAULT_DICT.is_file() else None


def tokenizer_version(settings: Settings | None = None) -> str:
    import jieba

    path = resolve_dict_path(settings)
    digest = hashlib.sha256()
    if path is not None:
        digest.update(path.read_bytes())
    return f"jieba-{jieba.__version__}-{digest.hexdigest()[:8]}-v1"


def configure_tokenizer(settings: Settings | None = None) -> Path | None:
    """用途：按词典加载一次 jieba，避免每条切片重复 initialize。"""
    global _configured_key
    import jieba

    if settings is None and _configured_key is not None:
        return Path(_configured_key) if _configured_key else None

    path = resolve_dict_path(settings)
    key = str(path) if path is not None else ""
    if _configured_key == key:
        return path
    cache_dir = PROJECT_ROOT / ".cache"
    cache_dir.mkdir(exist_ok=True)
    jieba.dt.tmp_dir = str(cache_dir)
    jieba.setLogLevel(logging.WARNING)
    jieba.initialize()
    if path is not None:
        with path.open("rb") as fh:
            jieba.load_userdict(fh)
    _configured_key = key
    return path


def _keep(token: str) -> str:
    text = (token or "").strip().lower()
    if not text or text in STOPWORDS:
        return ""
    if not _TOKEN_RE.fullmatch(text):
        return ""
    return text


def tokenize_for_index(title: str, heading_path: list[str], content: str) -> str:
    """索引侧：标题 + 章节 + 正文，cut_for_search，空格拼接。"""
    import jieba

    configure_tokenizer()
    parts: list[str] = []
    if (title or "").strip():
        parts.append(title.strip())
    for item in heading_path or []:
        text = str(item).strip()
        if text:
            parts.append(text)
    if (content or "").strip():
        parts.append(content.strip())
    kept = [_keep(word) for word in jieba.lcut_for_search("\n".join(parts))]
    return " ".join(word for word in kept if word)


def tokenize_for_query(text: str) -> list[str]:
    """查询侧：精确切分 lcut，去停用词。"""
    import jieba

    configure_tokenizer()
    seen: set[str] = set()
    out: list[str] = []
    for word in jieba.lcut(text or ""):
        token = _keep(word)
        if not token or token in seen:
            continue
        seen.add(token)
        out.append(token)
    return out


def build_tsquery(tokens: list[str], mode: str = "or") -> str:
    """mode='or' → '退款 | 时效'；'and' → '退款 & 时效'。"""
    cleaned = [_keep(token) for token in tokens]
    cleaned = [token for token in cleaned if token]
    if not cleaned:
        return ""
    if mode == "or":
        joiner = " | "
    elif mode == "and":
        joiner = " & "
    else:
        raise ValueError("mode 只能是 or 或 and。")
    return joiner.join(cleaned)
