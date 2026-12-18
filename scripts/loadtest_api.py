"""小流量压测：假 LLM 栈上提交任务并轮询终态。报告不含 API Key。"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

TERMINAL = {"completed", "failed", "cancelled", "expired"}


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _parse_gauge(text: str, name: str) -> float | None:
    prefix = name + " "
    for line in text.splitlines():
        if line.startswith("#") or not line:
            continue
        if line.startswith(prefix) and "{" not in line.split(" ", 1)[0]:
            try:
                return float(line.split()[-1])
            except ValueError:
                return None
    return None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _git_sha() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=_repo_root(),
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _git_dirty() -> bool:
    try:
        out = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=_repo_root(),
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
        return bool(out.strip())
    except (OSError, subprocess.SubprocessError):
        return True


def _parse_histogram_buckets(text: str, metric: str) -> dict[float, float]:
    buckets: dict[float, float] = {}
    prefix = f"{metric}_bucket"
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(prefix):
            continue
        if 'le="+Inf"' in line:
            continue
        if 'le="' not in line:
            continue
        bound = line.split('le="', 1)[1].split('"', 1)[0]
        try:
            buckets[float(bound)] = float(line.split()[-1])
        except ValueError:
            continue
    return buckets


def _parse_count(text: str, metric: str) -> float | None:
    prefix = f"{metric}_count"
    for line in text.splitlines():
        if line.startswith("#") or not line:
            continue
        name = line.split(" ", 1)[0]
        if name == prefix or name.startswith(prefix + "{"):
            try:
                return float(line.split()[-1])
            except ValueError:
                return None
    return None


def _require_histogram(text: str, metric: str) -> tuple[tuple[float, dict[float, float]] | None, str]:
    if not str(text or "").strip():
        return None, "响应为空"
    count = _parse_count(text, metric)
    buckets = _parse_histogram_buckets(text, metric)
    if count is None:
        return None, f"缺少 {metric}_count"
    if not buckets:
        return None, f"缺少 {metric} 有限桶"
    return (count, buckets), ""


def _fresh_metrics_error(history: float) -> str | None:
    if history > 0:
        return "失败：--fresh-metrics 要求运行前 Histogram _count=0，请重启 loadtest API 后重跑"
    return None


def _bucket_delta(before: dict[float, float], after: dict[float, float]) -> list[tuple[float, float]]:
    keys = sorted(set(before) | set(after))
    return [(key, after.get(key, 0.0) - before.get(key, 0.0)) for key in keys]


def _histogram_approx_p95(
    buckets: list[tuple[float, float]], total: float
) -> tuple[float | None, bool]:
    """有限桶线性插值。total 用 _count 差值。超出最大有限桶时 (None, True)。"""
    if total <= 0:
        return None, False
    ordered = sorted(buckets, key=lambda item: item[0])
    if not ordered:
        return None, True
    target = total * 0.95
    if ordered[-1][1] + 1e-9 < target:
        return None, True
    prev_count = 0.0
    prev_bound = 0.0
    for upper, count in ordered:
        if count >= target:
            span = upper - prev_bound
            need = target - prev_count
            width = count - prev_count
            if span <= 0 or width <= 0:
                return upper, False
            return prev_bound + span * (need / width), False
        prev_count = count
        prev_bound = upper
    return ordered[-1][0], False


async def _one(
    client: httpx.AsyncClient,
    *,
    base: str,
    headers: dict[str, str],
    timeout: float,
    index: int,
) -> dict:
    session_id = f"lt-{uuid.uuid4().hex}"
    idem = f"lt-{uuid.uuid4().hex}"
    started = time.perf_counter()
    try:
        response = await client.post(
            f"{base}/v1/chat",
            json={"question": "12*(3+4) 等于多少", "session_id": session_id},
            headers={**headers, "Idempotency-Key": idem},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": 0,
            "post_ms": (time.perf_counter() - started) * 1000,
            "e2e_ms": None,
            "task_status": "",
            "error": type(exc).__name__,
            "rejected_429": False,
            "timed_out": False,
        }
    post_ms = (time.perf_counter() - started) * 1000
    if response.status_code == 429:
        return {
            "ok": False,
            "status_code": 429,
            "post_ms": post_ms,
            "e2e_ms": None,
            "task_status": "",
            "error": "capacity_rejected",
            "rejected_429": True,
            "timed_out": False,
        }
    if response.status_code != 202:
        return {
            "ok": False,
            "status_code": response.status_code,
            "post_ms": post_ms,
            "e2e_ms": None,
            "task_status": "",
            "error": f"http_{response.status_code}",
            "rejected_429": False,
            "timed_out": False,
        }
    task_id = str((response.json() or {}).get("task_id") or "")
    deadline = time.perf_counter() + timeout
    last_status = "running"
    while time.perf_counter() < deadline:
        try:
            poll = await client.get(
                f"{base}/v1/tasks/{task_id}",
                headers=headers,
                timeout=min(10.0, timeout),
            )
        except httpx.HTTPError:
            await asyncio.sleep(0.1)
            continue
        if poll.status_code != 200:
            await asyncio.sleep(0.1)
            continue
        last_status = str((poll.json() or {}).get("status") or "")
        if last_status in TERMINAL:
            e2e_ms = (time.perf_counter() - started) * 1000
            return {
                "ok": last_status == "completed",
                "status_code": 202,
                "post_ms": post_ms,
                "e2e_ms": e2e_ms,
                "task_status": last_status,
                "error": "" if last_status == "completed" else last_status,
                "rejected_429": False,
                "timed_out": False,
            }
        await asyncio.sleep(0.1)
    return {
        "ok": False,
        "status_code": 202,
        "post_ms": post_ms,
        "e2e_ms": None,
        "task_status": last_status,
        "error": "timeout",
        "rejected_429": False,
        "timed_out": True,
        "index": index,
    }


async def _sample_inflight(client: httpx.AsyncClient, base: str, headers: dict[str, str], stop: asyncio.Event, samples: list[float]) -> None:
    while not stop.is_set():
        try:
            response = await client.get(f"{base}/metrics", headers=headers, timeout=5.0)
            if response.status_code == 200:
                value = _parse_gauge(response.text, "agent_task_executions_in_flight")
                if value is not None:
                    samples.append(value)
        except httpx.HTTPError:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.4)
        except TimeoutError:
            continue


def _markdown(report: dict) -> str:
    if report["llm_mode"] == "fake":
        llm_line = f"- 假 LLM 延迟：{report['fake_llm_delay_ms']}ms；语义/MCP/KB：{report['feature_flags']}"
    else:
        llm_line = f"- LLM：真实模型（小流量）；语义/MCP/KB：{report['feature_flags']}"
    lines = [
        f"# 压测报告 {report['version']}",
        "",
        f"- 时间：{report['ran_at']}",
        f"- git：{report['git_sha']} dirty={report['git_dirty']}",
        f"- 镜像：{report['image_tag']}",
        f"- digest：{report['image_digest'] or '（未提供）'}",
        f"- 配置：requests={report['requests']} concurrency={report['concurrency']} timeout={report['timeout_s']}s",
        llm_line,
        f"- 直方图窗口样本：{report['server_exec_samples']}（已扣历史 {report['server_exec_history']}）",
        f"- 说明：{report['notes']}",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| POST P50 (ms) | {report['post_p50_ms']} |",
        f"| POST P95 (ms) | {report['post_p95_ms']} |",
        f"| 任务端到端 P50 (ms) | {report['e2e_p50_ms']} |",
        f"| 任务端到端 P95 (ms) | {report['e2e_p95_ms']} |",
        f"| 服务端执行 Histogram 近似 P95 (s) | {report['server_exec_p95_s'] if report['server_exec_p95_s'] is not None else '超过最大有限桶'} |",
        f"| 配置并发 | {report['configured_concurrency']} |",
        f"| 观测最大 in-flight | {report['max_in_flight']} |",
        f"| 任务失败率 | {report['task_failure_rate']} |",
        f"| 429 | {report['rejected_429']} |",
        f"| 超时未终态 | {report['timed_out']} |",
        f"| 到达终态 | {report['terminal']} |",
        f"| 失败任务 | {report['failed']} |",
        "",
        report["recommendation"],
        "",
    ]
    return "\n".join(lines)


async def _run(args: argparse.Namespace) -> int:
    base = args.base_url.rstrip("/")
    headers = {"X-API-Key": args.api_key, "Content-Type": "application/json"}
    sem = asyncio.Semaphore(args.concurrency)
    results: list[dict] = []
    inflight: list[float] = []
    stop = asyncio.Event()

    metric = "agent_task_execution_duration_seconds"

    async def fetch_metrics(client: httpx.AsyncClient) -> str:
        try:
            response = await client.get(f"{base}/metrics", headers=headers, timeout=5.0)
        except httpx.HTTPError as exc:
            raise RuntimeError(f"请求失败：{type(exc).__name__}") from exc
        if response.status_code != 200:
            raise RuntimeError(f"HTTP {response.status_code}")
        return response.text

    async with httpx.AsyncClient() as client:
        try:
            before_text = await fetch_metrics(client)
        except RuntimeError as exc:
            print(f"失败：运行前 /metrics 不可用：{exc}")
            return 1
        before_snap, before_err = _require_histogram(before_text, metric)
        if before_snap is None:
            print(f"失败：运行前 /metrics 无法解析 Histogram：{before_err}")
            return 1
        history, before_buckets = before_snap
        fresh_err = _fresh_metrics_error(history) if args.fresh_metrics else None
        if fresh_err:
            print(fresh_err)
            return 1
        sampler = asyncio.create_task(_sample_inflight(client, base, headers, stop, inflight))

        async def bounded(index: int) -> dict:
            async with sem:
                return await _one(
                    client,
                    base=base,
                    headers=headers,
                    timeout=args.timeout,
                    index=index,
                )

        try:
            results = await asyncio.gather(*[bounded(i) for i in range(args.requests)])
        finally:
            stop.set()
            await sampler

        try:
            after_text = await fetch_metrics(client)
        except RuntimeError as exc:
            print(f"失败：运行后 /metrics 不可用：{exc}")
            return 1
        after_snap, after_err = _require_histogram(after_text, metric)
        if after_snap is None:
            print(f"失败：运行后 /metrics 无法解析 Histogram：{after_err}")
            return 1
        after_count, after_buckets = after_snap

    posts = [float(item["post_ms"]) for item in results if item.get("post_ms") is not None]
    e2e = [float(item["e2e_ms"]) for item in results if item.get("e2e_ms") is not None]
    rejected = sum(1 for item in results if item.get("rejected_429"))
    timed_out = sum(1 for item in results if item.get("timed_out"))
    terminal = [item for item in results if item.get("task_status") in TERMINAL]
    failed = sum(1 for item in terminal if item.get("task_status") != "completed")
    failure_rate = (failed / len(terminal)) if terminal else None
    delta_buckets = _bucket_delta(before_buckets, after_buckets)
    samples = after_count - history
    server_p95, overflow = _histogram_approx_p95(delta_buckets, samples)
    max_in_flight = max(inflight) if inflight else 0.0
    mode_label = "假 LLM" if args.llm_mode == "fake" else "真实 LLM 小流量"
    notes = (
        f"{mode_label}压测；服务端指标是 Histogram 近似 P95，用运行前后桶差值，"
        "按有限桶线性插值，宽桶内可能高于客户端经验分位。"
    )
    if overflow:
        notes += " 本次 P95 落在 +Inf（超过最大有限桶 300s），不给出具体秒数。"
    if args.fresh_metrics:
        notes += " 运行前 Histogram _count=0。"
    elif history > 0:
        notes += f" 已扣除启动前 {int(history)} 个样本。"
    if failure_rate is None:
        rec = "没有到达终态的任务，不能据此判断是否拆 worker。"
    elif failure_rate > 0 or timed_out > 0:
        rec = "出现失败或超时，不建议把当前并发当作可上线容量；先查卡住原因，不要急着拆 worker。"
    elif rejected > 0:
        rec = (
            "容量保护返回了 429，任务失败率不含这些请求。"
            " 槽位在 worker 收尾时才释放，客户端看到终态后立即重提可能撞窗；应对 429 做有限次退避重试，不要扩并发或改状态机来消掉。"
        )
    elif max_in_flight + 0.01 < args.concurrency:
        rec = "观测并发低于配置值，瓶颈可能在下游模型或提交节奏，还不能据此决定拆 worker。"
    else:
        rec = "配置并发下任务能跑完且无失败。是否拆 worker 取决于目标并发下的 P95 是否可接受；本轮没有实现任务硬超时。"

    report = {
        "version": "0.3.0",
        "ran_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": args.git_sha or _git_sha(),
        "git_dirty": _git_dirty(),
        "image_tag": args.image_tag,
        "image_digest": args.image_digest,
        "base_url": base,
        "requests": args.requests,
        "concurrency": args.concurrency,
        "configured_concurrency": args.concurrency,
        "timeout_s": args.timeout,
        "llm_mode": args.llm_mode,
        "fake_llm_delay_ms": args.fake_llm_delay_ms if args.llm_mode == "fake" else None,
        "feature_flags": args.feature_flags,
        "server_exec_samples": int(samples) if samples >= 0 else None,
        "server_exec_history": int(history),
        "notes": notes,
        "post_p50_ms": round(_percentile(posts, 50) or 0.0, 2),
        "post_p95_ms": round(_percentile(posts, 95) or 0.0, 2),
        "e2e_p50_ms": round(_percentile(e2e, 50) or 0.0, 2) if e2e else None,
        "e2e_p95_ms": round(_percentile(e2e, 95) or 0.0, 2) if e2e else None,
        "server_exec_p95_s": round(server_p95, 4) if server_p95 is not None else None,
        "server_exec_p95_overflow": overflow,
        "max_in_flight": max_in_flight,
        "task_failure_rate": round(failure_rate, 4) if failure_rate is not None else None,
        "rejected_429": rejected,
        "timed_out": timed_out,
        "terminal": len(terminal),
        "failed": failed,
        "completed": sum(1 for item in terminal if item.get("task_status") == "completed"),
        "mean_post_ms": round(statistics.fmean(posts), 2) if posts else None,
        "recommendation": rec,
    }
    text = _markdown(report)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.suffix.lower() == ".json":
            out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            md = out.with_suffix(".md")
            md.write_text(text, encoding="utf-8")
        else:
            out.write_text(text, encoding="utf-8")
            json_path = out.with_suffix(".json")
            json_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
    print(text)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if timed_out == 0 and (failure_rate or 0) == 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="API 小流量压测")
    parser.add_argument("--base-url", default="http://127.0.0.1:8001")
    parser.add_argument("--api-key", required=True)
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--output", default="")
    parser.add_argument("--git-sha", default="")
    parser.add_argument("--image-tag", default="agent-harness-api:0.3.0")
    parser.add_argument("--image-digest", default="")
    parser.add_argument("--llm-mode", choices=("fake", "real"), default="fake")
    parser.add_argument("--fake-llm-delay-ms", type=int, default=500)
    parser.add_argument(
        "--feature-flags",
        default="EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false MCP_CONFIG= KB_IDS=",
    )
    parser.add_argument("--fresh-metrics", action="store_true")
    args = parser.parse_args(argv)
    if args.requests < 1 or args.concurrency < 1:
        print("失败：--requests 与 --concurrency 必须 >= 1")
        return 1
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
