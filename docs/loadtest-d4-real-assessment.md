# D4 真实模型小流量补测与 worker 判断

## 测试配置

- 日期：2026-12-18（UTC 15:29）
- 测试对象：`agent-harness-api:0.3.0`，镜像 digest `sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424`
- 测试栈：`deploy/compose.loadtest.yml` 的独立 loadtest 项目，独立 Postgres，不使用生产库
- API 镜像代码提交：`0efd0ed`（`v0.3.0`）；本轮测试工具所在分支：`ops/d4-real-capacity`（`0ea2eee`）
- 目标并发：4（loadtest API `API_MAX_CONCURRENCY=4`）；客户端并发 4，共 20 个请求
- 模型：真实 DeepSeek `deepseek-flash`（小流量）
- 任务：`12*(3+4) 等于多少`，每任务独立 session 和幂等键
- 功能开关：`EMBEDDING_ENABLED=false`、`SEMANTIC_ENABLED=false`、`MCP_CONFIG=`、`KB_IDS=`

## 压测结果

完整数据见 [loadtest-d4-real.md](loadtest-d4-real.md)、[loadtest-d4-real.json](loadtest-d4-real.json)。

| 指标 | 结果 |
|---|---|
| 请求数 / 并发 | 20 / 4 |
| 到达终态 | 20 |
| 完成 | 20 |
| 失败 | 0 |
| 429 | 0 |
| 超时未终态 | 0 |
| POST P50 / P95 | 13.6 ms / 47.13 ms |
| 任务端到端 P50 / P95 | 883.81 ms / 1125.25 ms |
| 服务端执行 Histogram 近似 P95 | 1.6667 s |
| 观测最大 in-flight | 4 |
| 心跳 miss / reaper 回收 | 0 / 0 |

## 资源观察

采样原始数据见 [d4-real-resources.csv](d4-real-resources.csv)。采样约 1–3 秒一次，只有 8 个样本，属于粗粒度观察，不是长时间稳定性测试。

| 资源 | 基线 | 峰值 | 结束 |
|---|---:|---:|---:|
| API 容器内存（Docker MemUsage） | 约 102.9 MiB | 约 109 MiB | 约 108.2 MiB |
| API 容器 CPU | 约 0.2% | 47.44% | 约 0.2% |
| API 进程线程数 | 19 | 59 | 27 |
| `agent_loadtest` 数据库连接数（排除采样 psql 自身） | 8 | 10 | 10 |

测试后当前进程的 `agent_task_executions_total{outcome="completed"}` 为 20，`agent_task_executions_in_flight` 为 0，心跳 miss 和租约回收均为 0。

## worker 判断

**本轮结论：目标并发 4 的小流量真实模型测试下，单 API 进程足够，暂不拆 worker。**

判断依据：

- 20/20 任务完成，失败和 429 均为 0；
- 观测最大 in-flight 达到配置的 4；
- 内存约 109 MiB、线程峰值 59、Postgres 连接峰值 10，没有看到资源耗尽；
- 没有心跳 miss、租约回收和超时未终态；
- 当前证据没有触发 E1 的拆 worker 条件。

但这不等于“生产容量已经验证”：

- 样本只有 20 个、持续时间短，没有做长时间 soak；
- 只有一个固定简单问题，没有覆盖工具、知识库、语义、MCP、waiting/中断或长任务；
- 没有定义吞吐量/QPS 或 P95 SLO，只验证了当前目标并发 4；
- 没有验证多 API 实例、硬超时和任务恢复；
- 真实模型网络延迟有波动，20 个样本的 P95 只适合作为本轮基线。

**下一步建议（历史）：保持单进程，继续用当时的 `API_MAX_CONCURRENCY`；更高目标并发/QPS、多实例或硬超时再评估 E1/E2。**

### 后续拓扑更新（不删除本轮 D4 证据）

自 `ops/api-concurrency-12` 起，目标改为：**1×API（默认并发 12）+ 1×知识库 worker**（Postgres `kb_job` 队列，无 Redis/Celery、无第二 API）。D4 的「4 并发暂不拆通用 Agent worker」结论仍然成立；知识库耗时工作已拆到独立 kb-worker。API-only 12 并发见 [loadtest-c12.md](loadtest-c12.md)；API 与 kb-worker 并行见 [loadtest-c12-with-kb-worker.md](loadtest-c12-with-kb-worker.md)。

## 测试环境发现（不属于业务代码）

1. `deploy/secrets/llm_api_key` 当时返回 401；本轮真实模型测试临时使用本地 `.env` 中的 LLM key，通过未跟踪的临时 secret 注入。生产部署前必须把这个 secret 换成有效值。
2. WSL Docker 网络内无法解析 `api.deepseek.com`；本轮临时添加了 `api.deepseek.com` 的 `extra_hosts` 映射，使任务可以访问真实模型。生产网络应保证容器 DNS 正常。
3. 临时 secret、真实模型 compose override 和采样脚本均未提交；只提交了测试报告、资源 CSV 和本说明。

## 本轮没有做

- 没有拆 worker，没有引入 Celery/Redis；
- 没有修改 API 状态机或并发语义；
- 没有做长稳测试、峰值 QPS 测试、waiting/中断任务恢复测试。
