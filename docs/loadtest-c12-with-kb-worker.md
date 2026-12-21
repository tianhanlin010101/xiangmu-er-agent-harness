# API 12 并发 + kb-worker 联合压测（阶段 5）

- 时间：2026-12-21T19:02:21Z
- git：`fe98826` dirty=True（压测时 tracked 有 compose/依赖钉扎改动；见下方风险）
- 镜像：`agent-harness-api:0.3.0`（digest `sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424`）
- 栈：1×API（`API_MAX_CONCURRENCY=12`）+ 1×kb-worker + Postgres + 假 LLM + Weaviate **1.32.4**
- 假 LLM 延迟：500ms；API 侧 `EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false`；worker 侧 `KB_WORKER_FAKE_EMBEDDING=true`
- 原始 JSON：`docs/loadtest-c12-with-kb-worker.json`

## 联合窗口做法

1. 停 kb-worker，入队 15 个 `index` 任务（`seed_kb_index_job.py`）。
2. 重启 API（Histogram `_count=0`），再启动 kb-worker。
3. 立即跑 `loadtest_api.py`：12 请求 / 并发 12 / `--fresh-metrics`。
4. Worker 日志在 `19:02:19`–`19:02:20` 连续 `kb_job_claimed` / `kb_job_succeeded`；API 报告时间 `19:02:21`，窗口重叠。

运行时进程：`agent-loadtest-api-1` + `agent-loadtest-kb-worker-1`（各 1），无第二 API、无 Redis/Celery。

## API 指标（本轮）

| 指标 | 值 |
|---|---|
| 到达终态 / 完成 / 失败 | 12 / 12 / 0 |
| 429 | **0** |
| 观测最大 in-flight | **12.0** |
| 端到端 P50 / P95 | 856 ms / **968 ms** |
| 服务端 Histogram 近似 P95 | 0.975 s |
| POST P50 / P95 | 109 ms / 144 ms |
| 任务失败率 | 0.0 |

## 对比 API-only 基线（`docs/loadtest-c12.md` 一波 A）

| 指标 | API-only（wave1） | 联合（本轮） |
|---|---:|---:|
| e2e P95 | 1030 ms | **968 ms** |
| 失败 / 429 | 0 / 0 | 0 / 0 |
| max_in_flight | 12 | 12 |
| 服务端 Hist P95 | 0.975 s | 0.975 s |

结论：假 LLM 下，kb-worker 串行跑 index **未**导致 API 失败、429 或明显卡死；P95 与基线同量级（本轮略低，属噪声）。

## Worker / 资源粗采样（压测后空闲）

| 项 | 值 |
|---|---|
| kb-worker 本轮 | 15×index 在联合窗口内陆续 `succeeded`（假 embedding） |
| Postgres 连接（`agent_loadtest`） | 15 |
| API 内存 / CPU | ~109 MiB / ~0.2%（空闲采样） |
| kb-worker 内存 | ~106 MiB |
| 拓扑容器 | api、kb-worker、postgres、fake-llm、weaviate |

## Compose / 依赖修正（本阶段）

- `compose.loadtest.yml`：kb-worker 服务；挂载 `../src`（`PYTHONPATH=/app/src`）以便未重建镜像时用最新 worker；假 embedding 环境变量；Weaviate → **1.32.4**（匹配 `weaviate-client==4.25.1`）。
- `compose.prod.yml` / `docker-compose.yml`：Weaviate 同步升到 1.32.4；prod 已含 kb-worker。
- `requirements.txt` / `pyproject.toml`：钉死 `weaviate-client==4.25.1`（旧镜像曾解析到 3.26.7，无 `weaviate.classes`）。

## 风险 / 限制

- 当前 loadtest **镜像层**仍缺正确 weaviate 依赖时，需宿主机 wheel 离线装入或重建镜像；容器内 DNS 曾失败，重建需可用 PyPI/镜像源。
- 假 embedding + 短文档，单 index 耗时很短；联合重叠靠 backlog 保证，不代表真实 embedding 负载。
- **不能代替真实模型 12 并发**，也不能代替真实 embedding 索引压测。
- 本报告 `git_dirty=true`；提交本阶段后工作区应变干净。

## 复现

```powershell
# WSL
cd deploy
docker compose -f compose.loadtest.yml --env-file loadtest/.env.loadtest up -d --no-build
# 停 worker → 多次 seed → 启 worker → 立刻压测（见 README）
```
