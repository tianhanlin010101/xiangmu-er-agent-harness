# API 并发 12：假 LLM 压测记录（阶段 1）

- 日期：2026-12-21（UTC 18:04）
- 提交：`8c2f0dc`（`ops/api-concurrency-12`）；压测时 **`git_dirty=false`**（tracked 工作区干净；`loadtest_api.py` 用 `git status --porcelain --untracked-files=no`）
- 镜像：`agent-harness-api:0.3.0`（digest `sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424`）
- 运行配置：`deploy/compose.loadtest.yml` 注入 `API_MAX_CONCURRENCY=12`
- 栈：1×API + 1×Postgres + 1×假 LLM；假 LLM 延迟 500ms；无语义/MCP/KB
- API 进程数：**1**

## A. 满容量一波（证明 12 路可同时跑）

| 项 | 结果 |
|---|---|
| 请求 / 客户端并发 | 12 / 12 |
| 到达终态 / 完成 / 失败 | 12 / 12 / 0 |
| 429 | **0** |
| 观测最大 in-flight | **12.0** |
| 端到端 P50 / P95 | 928 ms / 1030 ms |
| 服务端 Histogram 近似 P95 | 0.975 s |
| POST P50 / P95 | 123 ms / 141 ms |

## B. 持续提交（证明超额返回 429）

| 项 | 结果 |
|---|---|
| 请求 / 客户端并发 | 36 / 12 |
| 到达终态 / 完成 / 失败 | 19 / 19 / 0 |
| 429 | **17**（不计失败率；客户端无退避重试） |
| 观测最大 in-flight | **12.0** |
| 端到端 P50 / P95 | 853 ms / 1054 ms |
| 服务端 Histogram 近似 P95 | 0.975 s |

原始 JSON：`docs/loadtest-c12.json`（B）；一波明细：`docs/loadtest-c12-wave1.json`（A）。两份报告均 `git_dirty: false`。

## 资源观察（粗采样）

| 资源 | 空闲 | 负载窗口观察 |
|---|---:|---:|
| API 容器内存 | ~116 MiB | ~117 MiB（本轮 stats 采样偏稀；此前同栈满负载约 124 MiB） |
| API 容器 CPU | ~0.2% | 采样见 ~21%；此前同栈满负载约 70% |
| Postgres 连接（`agent_loadtest`） | 11 | 11 |
| API 进程数 | 1 | 1 |

线程数随心跳/池化会高于 12，不作为失败条件。

## 结论（阶段 1）

- 单 uvicorn 进程可将活跃任务并发提到 **12**；`max_in_flight=12`。
- 同一波 12 个请求全部完成，失败率 0，无超时。
- 超过容量时仍返回 **429**（现有语义）。
- 未改会话锁/幂等/状态机；未引入 Redis、第二 API 进程或知识库 worker。
- 本轮在干净工作区复测，报告 `git_dirty=false`。

**不能代替真实模型 12 并发结论**。知识库索引并行见 [loadtest-c12-with-kb-worker.md](loadtest-c12-with-kb-worker.md)。

## 复现

```powershell
docker compose -f deploy/compose.loadtest.yml --env-file deploy/loadtest/.env.loadtest up -d --force-recreate --no-build
# 确保 git status --porcelain --untracked-files=no 为空
$sha = (git rev-parse --short HEAD).Trim()
$digest = (wsl docker image inspect --format "{{.Id}}" agent-harness-api:0.3.0).Trim()
.\.venv\Scripts\python.exe scripts\loadtest_api.py --base-url http://127.0.0.1:8001 --api-key loadtest-api-key --requests 12 --concurrency 12 --fresh-metrics --git-sha $sha --image-tag agent-harness-api:0.3.0 --image-digest $digest --output docs\loadtest-c12-wave1.json
.\.venv\Scripts\python.exe scripts\loadtest_api.py --base-url http://127.0.0.1:8001 --api-key loadtest-api-key --requests 36 --concurrency 12 --git-sha $sha --image-tag agent-harness-api:0.3.0 --image-digest $digest --output docs\loadtest-c12.json
```
