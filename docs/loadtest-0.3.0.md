# 压测报告 0.3.0

- 时间：2026-12-17T20:00:23Z
- git：fdd047c dirty=False
- 镜像：agent-harness-api:0.3.0
- digest：sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424
- 配置：requests=40 concurrency=4 timeout=60.0s
- 假 LLM 延迟：500ms；语义/MCP/KB：EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false MCP_CONFIG= KB_IDS=
- 直方图窗口样本：39（已扣历史 0）
- 说明：假 LLM 压测；服务端指标是 Histogram 近似 P95，用运行前后桶差值，按有限桶线性插值，宽桶内可能高于客户端经验分位。

| 指标 | 值 |
|---|---|
| POST P50 (ms) | 26.34 |
| POST P95 (ms) | 48.74 |
| 任务端到端 P50 (ms) | 661.06 |
| 任务端到端 P95 (ms) | 802.86 |
| 服务端执行 Histogram 近似 P95 (s) | 0.975 |
| 配置并发 | 4 |
| 观测最大 in-flight | 4.0 |
| 任务失败率 | 0.0 |
| 429 | 1 |
| 超时未终态 | 0 |
| 到达终态 | 39 |
| 失败任务 | 0 |

容量保护返回了 429，任务失败率不含这些请求。 槽位在 worker 收尾时才释放，客户端看到终态后立即重提可能撞窗；应对 429 做有限次退避重试，不要扩并发或改状态机来消掉。
