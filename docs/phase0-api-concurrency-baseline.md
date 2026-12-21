# 阶段 0：API 并发与知识库入口只读基线

- 基线提交：`c7ab624`（`D5: Postgres 备份脚本与恢复演练最小方案`）
- 检查方式：只读（`git show` / `git grep`），**未修改**任何 `src/` 或配置文件
- 日期：2026-12-22
- 对应方案：[kb-worker-implementation-plan.md](kb-worker-implementation-plan.md)

## 1. 结论摘要

| 问题 | 基线事实（c7ab624） |
|---|---|
| API 并发配置在哪 | `Settings.api_max_concurrency` 默认 **2**；环境变量 `API_MAX_CONCURRENCY`；`create_app` → `ExecutionService(max_concurrency=…)` |
| 并发如何生效 | 进程内 `threading.BoundedSemaphore` + `ThreadPoolExecutor(max_workers=N)`；满则 **429** `too_many_requests` |
| 会话 / 幂等边界 | 会话锁、幂等锁均在 **单进程内存**；同 session 活跃任务 → **409** `session_busy`；不适合多 API 进程 |
| 知识库入口 | CLI：`scripts/ingest_kb.py`、`scripts/index_kb_chunks.py`；工厂：`build_ingestor` / `build_indexer` |
| 可复用逻辑 | `Ingestor`（解析/切块/入库）、`indexer.index_pending`、`PgFtsStore`、现有 migrations `001`–`005` |
| 不可当队列用 | `kb_ingest_run` 是审计/运行记录，无领取/租约语义 |
| D4 证据边界 | 真实模型 **4 并发 / 20 任务**；不能证明 12 并发或 KB 并行 |

与方案无冲突：单 uvicorn、进程内锁、CLI 同步入库/索引、无 Redis/Celery/通用 Agent worker。后续阶段可按方案推进，无需扩大范围。

## 2. API 并发与线程模型

### 配置落点

| 位置 | 基线值 / 行为 |
|---|---|
| `src/agent_app/config.py` | `api_max_concurrency: int = 2`；`< 1` 校验失败 |
| `.env.example` / `deploy/.env.example` | `API_MAX_CONCURRENCY=2` |
| `deploy/compose.loadtest.yml` | 压测栈显式 `API_MAX_CONCURRENCY=4`（覆盖默认） |
| `src/agent_app/api/main.py` | lifespan 创建 `ExecutionService`，传入 `settings.api_max_concurrency` |
| 相关测试 | `tests/test_api_skeleton.py`、`tests/test_api_tasks.py`、`tests/test_execution_service.py` 等默认按 2 断言/构造 |

### 执行模型（`api/execution.py`）

- `_slots = BoundedSemaphore(max_concurrency)`：非阻塞获取失败 → 429。
- `_pool = ThreadPoolExecutor(max_workers=max_concurrency)`：任务工作线程上限 = 配置值。
- `_session_locks` / `_held`：按 `(tenant, store, session)` 进程内互斥；活跃 `running`/`waiting` → 409。
- `_idem_locks`（引用计数锁）+ 任务存储幂等记录：同 key 内容一致重放，不一致 → 409 `idempotency_conflict`。
- 另有 **reaper 守护线程**、每任务 **heartbeat 线程**；OS 线程总数 **大于** `API_MAX_CONCURRENCY` 属预期（与方案一致，不把“总线程=20”当验收）。

### 部署形态

- 单 API 容器 / 单 uvicorn 进程（loadtest 与 prod compose 均无多 worker 启动）。
- 无 Redis；会话/幂等不跨进程共享。方案要求保持单进程时，**不必**做 DB 级跨进程锁。

## 3. 知识库可复用入口

| 入口 | 职责 | 复用点 |
|---|---|---|
| `scripts/ingest_kb.py` | 同步上传 Markdown；可选顺带 FTS/向量 | 调 `build_ingestor` / `build_indexer` |
| `scripts/index_kb_chunks.py` | 把 pending 切片写入 Weaviate；可重跑 | `indexer.index_pending`、`--reindex` / `--retry-failed` 等 |
| `factory.build_ingestor` | 组装 `Ingestor` + stores | worker 应复用，勿复制解析 |
| `factory.build_indexer` | 向量索引器 | 阶段 3 优先只接索引任务 |
| `knowledge/ingestion.py` | 解析、切块、写文档/切片、写 `kb_ingest_run` | 业务逻辑主体 |
| `knowledge/indexer.py` | `index_pending` | 索引任务执行体 |
| migrations `001`–`005` | 表结构含 `kb_ingest_run` 等 | **保留**；队列需**新表**（方案阶段 2） |

明确缺口（基线无）：持久化任务队列、领取/租约、独立 worker 进程入口。

## 4. D4 基线（不可外推到 12）

依据 `docs/loadtest-d4-real-assessment.md`（已在 c7ab624）：

- 配置：`API_MAX_CONCURRENCY=4`，客户端并发 4，共 20 请求，真实 DeepSeek 小流量。
- 结果：20/20 完成，0 失败 / 0 429；端到端 P95 ≈ 1.1 s；API 内存峰值 ≈ 109 MiB；线程峰值 59；PG 连接峰值 10。
- 判断：目标并发 4 下单进程足够，**暂不拆**通用 Agent worker。
- 限制：短样本、简单题、未开 KB/语义/MCP；**不能**证明 12 并发或「API + KB 索引并行」。

压测工具：`scripts/loadtest_api.py` + `deploy/compose.loadtest.yml`（假 LLM 默认栈）。

## 5. 各阶段预计改动边界（仅清单，本阶段不实现）

| 阶段 | 预计触及 | 明确不做 |
|---|---|---|
| 0（本阶段） | 仅文档：本文件 + 恢复方案 md | 不改业务代码 |
| 1 | 配置默认/示例改为 12；相关测试与 README/压测说明；假 LLM 12 并发记录 | 无 KB 队列/worker；无 Redis；无多 API 进程 |
| 2 | 新 migration（任务表）、job store、管理员入队 CLI、测试 | 无 worker 循环；不执行入库/索引；不改 API 行为 |
| 3 | 独立 worker 入口；领取/租约/重试；先只跑索引任务 | 不接入完整入库；不改 Compose 大规模；无 Agent worker |
| 4 | worker 接入 ingest/parse/chunk；共享卷约定 | 无前端/上传产品；不拆在线检索服务 |
| 5 | Compose 加 worker 服务；联合压测；更新 D4/README | 无第二 API、无 Redis/Celery、不自动发版 |

## 6. 风险与注意

1. 代码默认 2、loadtest compose 为 4、方案目标 12——改配置时需同步示例、测试断言与文档，避免散落魔法数。
2. 进程内会话/幂等锁 ⇒ 加第二个 API 进程会破坏语义；方案已排除，须守住。
3. `kb_ingest_run` 与队列表职责分离：审计 vs 领取/租约。
4. D4 线程峰值已远超 `max_concurrency`；阶段 1 验收勿以「OS 线程≤12」为失败条件。
5. 本工作区若已有未提交的阶段 1/2 改动，**不属于**本阶段 0 交付；阶段 0 提交应仅含文档。

## 7. 本阶段未做

- 未修改 `src/`、`.env*`、compose、测试代码。
- 未实现阶段 1 及之后（含 worker、任务表、12 并发改配）。
- 未 push / 开 PR / 打 tag。
