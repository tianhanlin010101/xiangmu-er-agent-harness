"""知识库错误。消息用中文，并带可操作的修复提示。"""


class KnowledgeError(Exception):
    """知识库相关错误的基类。"""


class KnowledgeBaseNotFound(KnowledgeError):
    """找不到知识库。"""


class KnowledgeBaseDisabled(KnowledgeError):
    """知识库已停用。"""


class RuleNotFound(KnowledgeError):
    """找不到切块规则。"""


class RuleInvalid(KnowledgeError):
    """切块规则不满足硬约束。"""


class ConfigError(KnowledgeError):
    """参数、知识库或规则配置错误，整批中止。"""


class IngestFailedError(KnowledgeError):
    """本次上传失败：不写文档和切片，不中止整批，不改已有文档。"""


class ParseError(IngestFailedError):
    """frontmatter 或 Markdown 解析失败。"""


class ChunkError(IngestFailedError):
    """切块或切片校验失败。"""


class OversizeBlockError(IngestFailedError):
    """表格或代码超过最大块且无法安全拆分。"""

    def __init__(
        self,
        message: str,
        *,
        source_uri: str = "",
        heading: str = "",
        block_kind: str = "",
        start_line: int = 0,
        end_line: int = 0,
        length: int = 0,
        max_chunk_size: int = 0,
        reason: str = "",
    ) -> None:
        super().__init__(message)
        self.source_uri = source_uri
        self.heading = heading
        self.block_kind = block_kind
        self.start_line = start_line
        self.end_line = end_line
        self.length = length
        self.max_chunk_size = max_chunk_size
        self.reason = reason


class DatabaseUnavailable(KnowledgeError):
    """PostgreSQL 不可用。"""


class EmbeddingError(KnowledgeError):
    """调用 embedding 接口失败。"""


class WeaviateUnavailable(KnowledgeError):
    """Weaviate 不可用。"""
