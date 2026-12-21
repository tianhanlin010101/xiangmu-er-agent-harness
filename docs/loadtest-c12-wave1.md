# 压测报告 0.3.0

- 时间：2026-12-21T18:04:24Z
- git：8c2f0dc dirty=False
- 镜像：agent-harness-api:0.3.0
- digest：sha256:b2cd13b98027907586caea2cd4138831f3529a2e0def2108caa69d8d84967424
- 配置：requests=12 concurrency=12 timeout=60.0s
- 假 LLM 延迟：500ms；语义/MCP/KB：EMBEDDING_ENABLED=false SEMANTIC_ENABLED=false MCP_CONFIG= KB_IDS=
- 直方图窗口样本：12（已扣历史 0）
- 说明：假 LLM压测；服务端指标是 Histogram 近似 P95，用运行前后桶差值，按有限桶线性插值，宽桶内可能高于客户端经验分位。 运行前 Histogram _count=0。

| 指标 | 值 |
|---|---|
| POST P50 (ms) | 123.02 |
| POST P95 (ms) | 141.41 |
| 任务端到端 P50 (ms) | 927.7 |
| 任务端到端 P95 (ms) | 1030.0 |
| 服务端执行 Histogram 近似 P95 (s) | 0.975 |
| 配置并发 | 12 |
| 观测最大 in-flight | 12.0 |
| 任务失败率 | 0.0 |
| 429 | 0 |
| 超时未终态 | 0 |
| 到达终态 | 12 |
| 失败任务 | 0 |

配置并发下任务能跑完且无失败。是否拆 worker 取决于目标并发下的 P95 是否可接受；本轮没有实现任务硬超时。
