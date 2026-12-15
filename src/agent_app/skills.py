"""扫描 skills/*/SKILL.md，提供目录与正文。构造时不读文件。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str


class SkillLibrary:
    def __init__(self, root: str | Path | None) -> None:
        text = str(root).strip() if root is not None else ""
        self._root = Path(text) if text else None
        self._loaded = False
        self._skills: dict[str, Skill] = {}

    def catalog(self) -> str:
        self._ensure()
        if not self._skills:
            return ""
        lines = ["可用技能（需要时调用 skill 工具读取全文）："]
        for skill in self._skills.values():
            lines.append(f"- {skill.name}：{skill.description}")
        return "\n".join(lines)

    def body(self, name: str) -> str | None:
        self._ensure()
        skill = self._skills.get((name or "").strip())
        return None if skill is None else skill.body

    def _ensure(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._root is None or not self._root.is_dir():
            return
        for path in sorted(self._root.glob("*/SKILL.md")):
            skill = _parse(path)
            if skill is None:
                continue
            if skill.name in self._skills:
                logger.warning("技能重名，已跳过 %s（保留 %s）", path, skill.name)
                continue
            self._skills[skill.name] = skill


def _parse(path: Path) -> Skill | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("读取技能失败 %s（%s）", path, exc)
        return None
    if not text.startswith("---"):
        logger.warning("技能缺少 frontmatter，已跳过 %s", path)
        return None
    parts = text.split("---", 2)
    if len(parts) < 3:
        logger.warning("技能 frontmatter 不完整，已跳过 %s", path)
        return None
    try:
        meta = yaml.safe_load(parts[1])
    except yaml.YAMLError as exc:
        logger.warning("技能 YAML 无效，已跳过 %s（%s）", path, exc)
        return None
    if not isinstance(meta, dict):
        logger.warning("技能 frontmatter 不是映射，已跳过 %s", path)
        return None
    name = meta.get("name")
    description = meta.get("description")
    if not isinstance(name, str) or not name.strip():
        logger.warning("技能缺少 name，已跳过 %s", path)
        return None
    if not isinstance(description, str) or not description.strip():
        logger.warning("技能缺少 description，已跳过 %s", path)
        return None
    return Skill(
        name=name.strip(),
        description=description.strip(),
        body=parts[2].strip(),
    )
