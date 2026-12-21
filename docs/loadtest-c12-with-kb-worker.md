# API 12 并发 + kb-worker 联合压测（阶段 5）

- 时间：2026-12-21T19:14:55Z
- git：`e5317fb` **dirty=false**
- 镜像：`agent-harness-api:0.3.0`
- digest：`sha256:85916045d90ca74d3eb2683799fd9371551a04575018de07b5cf2acdd9178aa6`（本轮从当前分支重建）
- 栈：1×API（`API_MAX_CONCURRENCY=12`）+ 1×kb-worker + Postgres + 假 LLM + Weaviate **1.32.4**
- 假 LLM 延迟：500ms；API 侧 `EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false`；worker 侧 `KB_WORKER_FAKE_EMBEDDING=true`
- 原始 JSON：`docs/loadtest-c12-with-kb-worker.json`

## 镜像证据（无源码挂载）

重建后在镜像内校验：

| 检查项 | 结果 |
|---|---|
| `agent_app.knowledge.worker` | `/usr/local/lib/python3.11/site-packages/agent_app/knowledge/worker.py` |
| `weaviate-client` | **4.25.1**（来自 `requirements.txt` / `pyproject.toml` 钉扎，非运行时 pip） |
| kb-worker 挂载 | 仅 `knowledge/` 与 `seed_kb_index_job.py`；**无** `../src` |
| `PYTHONPATH` | unset |

## 联合窗口做法

1. 停 kb-worker，入队 15 个 `index` 任务（`seed_kb_index_job.py`）。
2. 重启 API（Histogram `_count=0`），再启动 kb-worker（镜像内代码）。
3. 立即跑 `loadtest_api.py`：12 请求 / 并发 12 / `--fresh-metrics`。
4. Worker 日志 `19:14:51`–`19:14:53` 连续 `kb_job_claimed` / `kb_job_succeeded`；API 报告时间 `19:14:55`，窗口重叠。

运行时进程：`agent-loadtest-api-1` + `agent-loadtest-kb-worker-1`（各 1），无第二 API、无 Redis/Celery。

## API 指标（本轮）

| 指标 | 值 |
|---|---|
| 到达终态 / 完成 / 失败 | 12 / 12 / 0 |
| 429 | **0** |
| 观测最大 in-flight | **12.0** |
| 端到端 P50 / P95 | 1329 ms / **1350 ms** |
| 服务端 Histogram 近似 P95 | 1.95 s |
| POST P50 / P95 | 143 ms / 181 ms |
| 任务失败率 | 0.0 |

## 对比 API-only 基线（`docs/loadtest-c12.md` 一波 A）

| 指标 | API-only（wave1） | 联合（本轮，重建镜像） |
|---|---:|---:|
| e2e P95 | 1030 ms | 1350 ms |
| 失败 / 429 | 0 / 0 | 0 / 0 |
| max_in_flight | 12 | 12 |

结论：假 LLM 下，kb-worker（镜像内）串行跑 index **未**导致 API 失败或 429；P95 高于 API-only 基线，仍可接受为同量级噪声/冷启动，未出现大面积卡死。

## Weaviate 1.28.5 → 1.32.4 升级检查

| 项 | 结果 |
|---|---|
| 本机 `agent-prod_*weaviate` / `prod_weaviate` 卷 | **不存在**（未做 prod 卷迁移验证） |
| 开发卷 `weaviate_data` | 保留原卷；复制为 `weaviate_data_pre132_verify_copy` 后用 **1.32.4** 启动 |
| 复制卷可读性 | `/v1/meta` → version `1.32.4`；`/v1/schema` 含既有 `KbChunk_v1_1024` → **通过** |
| loadtest 卷 | 已在 1.32.4 下使用（联合压测） |

## 风险 / 限制

- 假 embedding + 短文档，单 index 很快；重叠靠 backlog，不代表真实 embedding 负载。
- **不能代替真实模型 12 并发**，也不能代替真实 embedding 索引压测。
- 本机无 prod Weaviate 数据卷，**未**验证生产卷原地升级路径；仅验证了开发卷 `weaviate_data` 的复制启动。
- 镜像重建依赖宿主机/Docker 能访问 PyPI（本轮 `--network=host` + 官方源成功）。

## 复现

```powershell
# WSL：从仓库根重建镜像后
docker build --network=host -t agent-harness-api:0.3.0 -f Dockerfile .
cd deploy
docker compose -f compose.loadtest.yml --env-file loadtest/.env.loadtest up -d --force-recreate --no-build
# 停 worker → 多次 seed → 启 worker → 立刻压测（见 README）
```
