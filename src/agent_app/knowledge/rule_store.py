"""每个知识库一行规则。不维护版本历史。"""

from __future__ import annotations

from dataclasses import replace
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from agent_app.knowledge.exceptions import RuleInvalid, RuleNotFound
from agent_app.knowledge.models import ChunkRule, DEFAULT_HEADING_LEVELS, DEFAULT_SEPARATORS
from agent_app.knowledge.validation import validate_rule


class InMemoryRuleStore:
    """用途：单测。同一知识库只能有一条规则。"""

    def __init__(self) -> None:
        self.rules: list[ChunkRule] = []

    def get(self, rule_id: UUID) -> ChunkRule:
        for item in self.rules:
            if item.rule_id == rule_id:
                return item
        raise RuleNotFound(f"找不到规则 {rule_id}。请先创建知识库默认规则。")

    def current(self, knowledge_base_id: UUID) -> ChunkRule:
        for item in self.rules:
            if item.knowledge_base_id == knowledge_base_id:
                return item
        raise RuleNotFound(
            f"知识库 {knowledge_base_id} 没有当前规则。请运行 scripts/init_kb.py 创建默认规则。"
        )

    def insert(self, rule: ChunkRule, conn=None) -> ChunkRule:
        validate_rule(rule)
        if any(item.knowledge_base_id == rule.knowledge_base_id for item in self.rules):
            raise RuleInvalid(
                "同一知识库只能有一条规则。请用 update_kb_rule 修改，不要再插一条。"
            )
        self.rules.append(rule)
        return rule

    def update_current(self, knowledge_base_id: UUID, **changes) -> ChunkRule:
        current = self.current(knowledge_base_id)
        if "mode" not in changes:
            changes = {**changes, "mode": "custom"}
        nxt = replace(current, **changes)
        validate_rule(nxt)
        self.rules = [
            nxt if item.rule_id == current.rule_id else item for item in self.rules
        ]
        return nxt


class PgRuleStore:
    def __init__(self, db) -> None:
        self._db = db

    def get(self, rule_id: UUID) -> ChunkRule:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM kb_chunk_rule WHERE rule_id = %s", (rule_id,)
            ).fetchone()
        if not row:
            raise RuleNotFound(f"找不到规则 {rule_id}。请确认 rule_id 是否正确。")
        return _row_to_rule(row)

    def current(self, knowledge_base_id: UUID) -> ChunkRule:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM kb_chunk_rule WHERE knowledge_base_id = %s",
                (knowledge_base_id,),
            ).fetchone()
        if not row:
            raise RuleNotFound(
                f"知识库 {knowledge_base_id} 没有当前规则。请运行 scripts/init_kb.py。"
            )
        return _row_to_rule(row)

    def insert(self, rule: ChunkRule, conn=None) -> ChunkRule:
        validate_rule(rule)
        sql = """
        INSERT INTO kb_chunk_rule (
            rule_id, knowledge_base_id, mode,
            chunk_size, min_chunk_size, max_chunk_size, chunk_overlap, max_overlap_ratio,
            separators, heading_levels, keep_separator, table_policy, code_block_policy,
            trim_whitespace, updated_by
        ) VALUES (
            %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s
        )
        RETURNING *
        """
        params = (
            rule.rule_id,
            rule.knowledge_base_id,
            rule.mode,
            rule.chunk_size,
            rule.min_chunk_size,
            rule.max_chunk_size,
            rule.chunk_overlap,
            rule.max_overlap_ratio,
            Jsonb(rule.separators),
            Jsonb(rule.heading_levels),
            rule.keep_separator,
            rule.table_policy,
            rule.code_block_policy,
            rule.trim_whitespace,
            rule.updated_by,
        )
        try:
            if conn is not None:
                row = conn.execute(sql, params).fetchone()
                return _row_to_rule(row)
            with self._db.connection() as owned:
                row = owned.execute(sql, params).fetchone()
                owned.commit()
                return _row_to_rule(row)
        except Exception as exc:  # noqa: BLE001
            message = str(exc)
            if "kb_chunk_rule_kb_uniq" in message or "knowledge_base_id" in message:
                raise RuleInvalid(
                    "同一知识库只能有一条规则。请用 update_kb_rule 修改，不要再插一条。"
                ) from exc
            raise

    def update_current(self, knowledge_base_id: UUID, **changes) -> ChunkRule:
        current = self.current(knowledge_base_id)
        if "mode" not in changes:
            changes = {**changes, "mode": "custom"}
        nxt = replace(current, **changes)
        validate_rule(nxt)
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE kb_chunk_rule SET
                    mode = %s,
                    chunk_size = %s, min_chunk_size = %s, max_chunk_size = %s,
                    chunk_overlap = %s, max_overlap_ratio = %s,
                    separators = %s, heading_levels = %s, keep_separator = %s,
                    table_policy = %s, code_block_policy = %s, trim_whitespace = %s,
                    updated_by = %s, updated_at = now()
                WHERE rule_id = %s
                """,
                (
                    nxt.mode,
                    nxt.chunk_size,
                    nxt.min_chunk_size,
                    nxt.max_chunk_size,
                    nxt.chunk_overlap,
                    nxt.max_overlap_ratio,
                    Jsonb(nxt.separators),
                    Jsonb(nxt.heading_levels),
                    nxt.keep_separator,
                    nxt.table_policy,
                    nxt.code_block_policy,
                    nxt.trim_whitespace,
                    nxt.updated_by,
                    nxt.rule_id,
                ),
            )
            conn.commit()
        return self.get(nxt.rule_id)


def default_rule(knowledge_base_id, **overrides) -> ChunkRule:
    values = dict(
        rule_id=uuid4(),
        knowledge_base_id=knowledge_base_id,
        separators=list(DEFAULT_SEPARATORS),
        heading_levels=list(DEFAULT_HEADING_LEVELS),
    )
    values.update(overrides)
    return ChunkRule(**values)


def _row_to_rule(row) -> ChunkRule:
    return ChunkRule(
        rule_id=row["rule_id"],
        knowledge_base_id=row["knowledge_base_id"],
        mode=row["mode"] if "mode" in row and row["mode"] else "default",
        chunk_size=row["chunk_size"],
        min_chunk_size=row["min_chunk_size"],
        max_chunk_size=row["max_chunk_size"],
        chunk_overlap=row["chunk_overlap"],
        max_overlap_ratio=float(row["max_overlap_ratio"]),
        separators=list(row["separators"]),
        heading_levels=[int(item) for item in row["heading_levels"]],
        keep_separator=row["keep_separator"],
        table_policy=row["table_policy"],
        code_block_policy=row["code_block_policy"],
        trim_whitespace=row["trim_whitespace"],
        updated_by=row["updated_by"] if "updated_by" in row else "",
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )
