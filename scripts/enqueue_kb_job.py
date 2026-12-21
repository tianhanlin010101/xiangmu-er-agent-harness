"""管理员：知识库异步任务入队与查询。本脚本不执行入库/索引。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_app.config import load_settings
from agent_app.knowledge.exceptions import ConfigError, DatabaseUnavailable, KnowledgeError
from agent_app.knowledge.factory import build_job_store
from agent_app.knowledge.models import KbJob


def _print_job(job: KbJob) -> None:
    print(f"job_id={job.job_id}")
    print(f"job_type={job.job_type}")
    print(f"status={job.status}")
    print(f"knowledge_base_id={job.knowledge_base_id or ''}")
    print(f"attempts={job.attempts}/{job.max_attempts}")
    print(f"created_by={job.created_by}")
    print(f"created_at={job.created_at}")
    print(f"started_at={job.started_at or ''}")
    print(f"finished_at={job.finished_at or ''}")
    print(f"error={job.error}")
    print(f"payload={json.dumps(job.payload, ensure_ascii=False)}")


def _cmd_enqueue(args: argparse.Namespace) -> int:
    payload: dict = {}
    if args.type == "ingest":
        if not args.path.strip():
            raise ConfigError("ingest 需要 --path")
        if not args.kb_id.strip():
            raise ConfigError("ingest 需要 --kb-id")
        payload = {
            "source_path": args.path,
            "uploaded_by": args.by,
        }
        if args.doc_key:
            payload["doc_key"] = args.doc_key
        if args.version_label:
            payload["version_label"] = args.version_label
    else:
        if not args.document_id.strip() and not args.kb_id.strip():
            raise ConfigError("index 需要 --document-id 或 --kb-id")
        if args.document_id:
            payload["document_id"] = args.document_id
    kb_id = UUID(args.kb_id) if args.kb_id else None
    store = build_job_store(load_settings())
    job = store.enqueue(
        job_type=args.type,
        payload=payload,
        knowledge_base_id=kb_id,
        created_by=args.by or "admin",
        max_attempts=args.max_attempts,
    )
    _print_job(job)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    store = build_job_store(load_settings())
    job = store.get(UUID(args.job_id))
    if job is None:
        print(f"失败：找不到任务 {args.job_id}")
        return 1
    _print_job(job)
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    store = build_job_store(load_settings())
    jobs = store.list(
        knowledge_base_id=UUID(args.kb_id) if args.kb_id else None,
        status=args.status or None,
        job_type=args.type or None,
        limit=args.limit,
    )
    print(f"count={len(jobs)}")
    for job in jobs:
        print(
            f"{job.job_id}\t{job.job_type}\t{job.status}\t"
            f"kb={job.knowledge_base_id or '-'}\tattempts={job.attempts}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="知识库异步任务入队/查询（不执行；由 run_kb_worker 消费）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    enqueue = sub.add_parser("enqueue", help="写入 pending 任务")
    enqueue.add_argument("--type", choices=["ingest", "index"], required=True)
    enqueue.add_argument("--kb-id", default="", help="知识库 UUID")
    enqueue.add_argument(
        "--path",
        default="",
        help="ingest：源文件/目录路径（不含正文；worker 须能访问，可用 KB_DATA_ROOT）",
    )
    enqueue.add_argument("--document-id", default="", help="index：文档 UUID")
    enqueue.add_argument("--by", default="admin", help="创建人 / ingest 的 uploaded_by")
    enqueue.add_argument("--doc-key", default="")
    enqueue.add_argument("--version-label", default="")
    enqueue.add_argument("--max-attempts", type=int, default=3)
    enqueue.set_defaults(func=_cmd_enqueue)

    status = sub.add_parser("status", help="按 job_id 查询")
    status.add_argument("--job-id", required=True)
    status.set_defaults(func=_cmd_status)

    list_cmd = sub.add_parser("list", help="列出任务")
    list_cmd.add_argument("--kb-id", default="")
    list_cmd.add_argument("--status", default="", choices=["", "pending", "running", "succeeded", "failed"])
    list_cmd.add_argument("--type", default="", choices=["", "ingest", "index"])
    list_cmd.add_argument("--limit", type=int, default=50)
    list_cmd.set_defaults(func=_cmd_list)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, KnowledgeError, DatabaseUnavailable, ValueError) as exc:
        print(f"失败：{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
