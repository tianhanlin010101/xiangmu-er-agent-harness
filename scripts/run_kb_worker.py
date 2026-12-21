"""独立进程入口：知识库 ingest/index worker（与 API 同镜像、不同命令）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.knowledge.worker import main

if __name__ == "__main__":
    raise SystemExit(main())
