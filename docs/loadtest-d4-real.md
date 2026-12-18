# 压测报告 0.3.0

- 时间：2026-12-18T15:29:16Z
- git：0efd0ed dirty=False
- 镜像：agent-harness-api:0.3.0
- digest：sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424
- 配置：requests=20 concurrency=4 timeout=120.0s
- LLM：真实模型（小流量）；语义/MCP/KB：LLM=deepseek/deepseek-flash real; EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false MCP_CONFIG= KB_IDS=
- 直方图窗口样本：20（已扣历史 0）
- 说明：真实 LLM 小流量压测；服务端指标是 Histogram 近似 P95，用运行前后桶差值，按有限桶线性插值，宽桶内可能高于客户端经验分位。 运行前 Histogram _count=0。

| 指标 | 值 |
|---|---|
| POST P50 (ms) | 13.6 |
| POST P95 (ms) | 47.13 |
| 任务端到端 P50 (ms) | 883.81 |
| 任务端到端 P95 (ms) | 1125.25 |
| 服务端执行 Histogram 近似 P95 (s) | 1.6667 |
| 配置并发 | 4 |
| 观测最大 in-flight | 4.0 |
| 任务失败率 | 0.0 |
| 429 | 0 |
| 超时未终态 | 0 |
| 到达终态 | 20 |
| 失败任务 | 0 |

配置并发下任务能跑完且无失败。是否拆 worker 取决于目标并发下的 P95 是否可接受；本轮没有实现任务硬超时。
