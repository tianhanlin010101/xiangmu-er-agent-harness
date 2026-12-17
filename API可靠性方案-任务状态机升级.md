# 第三阶段：任务可靠性升级方案（可恢复、幂等、可观测）

> 给 Cursor 的实施说明。目标是在现有 `TaskRunner`、任务表、checkpointer、API Key 和进程内线程池之上，把任务升级成有租约、有幂等、有超时、可观测的持久化状态机。
>
> 执行仍在 API 进程内，本步不拆 worker，不引入队列。

## 0. 关键决策

- **运行环境分层**：新增 `APP_ENV`。生产档位要求任务表、checkpointer 都是 Postgres，且必须配置 API Key；不满足就启动失败。内存模式只给开发/测试。
- **租约只加给 API 任务**：API 提交/恢复的任务带有 `owner`、租约和心跳；CLI 保持原行为，不强制租约。API 的清理器不得处理没有租约的 CLI 任务。
- **幂等成为写接口契约**：`POST /v1/chat` 和 `POST /v1/resume` 必须带 `Idempotency-Key`，同 key 同请求返回同一任务，不同请求内容返回 409。
- **等待超时只作用于 API 任务**：API 任务进入 `waiting` 时写入 `waiting_expires_at`；过期由清理器转为新状态 `expired`。CLI 不传 TTL，行为不变。
- **状态机新增 `expired`**：活跃状态仍然是 `running`、`waiting`；`expired` 不再阻塞 session。
- **本步不做自动重试**：租约过期先标记 `failed`，等待过期标记 `expired`。不自动重跑，避免重复写长期记忆。
- **本步不做整体硬超时**：Python 线程无法强制终止。继续使用现有模型超时、工具超时和 `AGENT_MAX_STEPS`；等待 TTL 和租约到期解决的是不同问题。整体硬超时留到拆 worker 后做进程级终止。
- **仍然只支持单个 uvicorn 进程**：会话锁、全局并发名额仍在进程内；不要加 `--workers`。拆 worker 前还需把会话串行控制迁到共享存储。

## 1. 配置与启动校验

### 1.1 新增配置

在 `src/agent_app/config.py` 增加：

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `app_env` | `"dev"` | 只能是 `dev` / `test` / `prod` |
| `task_lease_seconds` | `30` | 任务租约时长 |
| `task_heartbeat_seconds` | `10` | 续租间隔 |
| `task_reaper_interval_seconds` | `15` | 清理器扫描间隔 |
| `task_waiting_ttl_seconds` | `900` | API 任务 waiting 过期时间 |
| `task_idempotency_ttl_seconds` | `86400` | 幂等记录保留时间 |

校验：

- 所有秒数必须大于 0。
- 必须满足 `task_lease_seconds >= task_heartbeat_seconds * 2`，避免续租抖动导致误判过期。
- `app_env` 非法值在 Settings 校验阶段直接失败。

`task_*` 用秒为单位，允许测试传很小的值。

### 1.2 生产档位校验

在 API 的 lifespan 里、`deps_factory` 之前检查；不要放进 CLI 的通用必填校验里：

- `app_env == "prod"` 时：
  - `task_store` 必须是 `postgres`；
  - `checkpointer` 必须是 `postgres`；
  - `api_key` 必须非空；
  - 依赖构建时 Postgres 连接失败按现有逻辑启动失败。
- 不满足时抛出带明确说明的启动错误，不要降级成内存或匿名访问。
- `app_env` 为 `dev` / `test` 时允许内存模式。

### 1.3 文档

- `.env.example` 增加上述配置及注释，说明 `APP_ENV=prod` 的要求。
- `README.md` 增加：生产档位、恢复语义、租约、幂等 Header、等待过期、`expired` 状态、任务列表、`/readyz`、`/metrics`。

## 2. 数据模型与迁移

### 2.1 任务模型

在 `src/agent_app/tasks/models.py` 的 `Task` 增加，全部带默认值，避免破坏现有构造：

- `owner: str = ""`：执行者/进程标识；
- `lease_expires_at: datetime | None = None`；
- `heartbeat_at: datetime | None = None`；
- `waiting_expires_at: datetime | None = None`。

状态增加 `expired`。现有状态集合变成：

```text
running, waiting, completed, cancelled, failed, expired
```

### 2.2 新 migration

新增 `src/agent_app/tasks/migrations/002_task_reliability.sql`。要求：

- 给 `agent_task` 增加上述四个字段，使用 `ADD COLUMN IF NOT EXISTS`；
- 更新状态检查约束，把 `expired` 加进去；已有库要能安全升级，不要重建表；
- 增加适合清理器查询的索引；
- 新建幂等记录表。建议表名 `agent_task_idempotency`，字段至少包括：

| 字段 | 含义 |
|---|---|
| `tenant_id`、`store_id`、`operator_id` | 调用方范围 |
| `endpoint` | `chat` / `resume` |
| `idem_key` | 客户端请求头中的 Key |
| `request_hash` | 规范化请求内容的 SHA-256 |
| `task_id` | 对应的任务 |
| `created_at`、`expires_at` | 创建和过期时间 |

唯一约束：`(tenant_id, store_id, operator_id, endpoint, idem_key)`。另建 `expires_at` 索引。

- 修改 `PgTaskStore._ensure_schema`，按文件名顺序执行 migrations 目录下所有 SQL，而不是只执行 `001_agent_task.sql`。
- 所有 migration 都必须可重复执行。

### 2.3 任务快照

`TaskView` 增加：

- 新状态 `expired`；`TaskView.status` 收紧成 Literal 枚举（`running` / `waiting` / `completed` / `cancelled` / `failed` / `expired`）；
- `waiting_expires_at`（非 waiting 时为 null）。

不要把 `owner`、租约内部字段暴露给普通客户端。

## 3. 任务存储层

`TaskStore` 协议、`NullTaskStore`、`PgTaskStore` 一起升级。建议新增/调整如下能力（方法名可调整，但行为必须满足）：

### 3.1 生命周期

- `create(...)` 和 `claim_waiting(...)` 支持可选 `owner`、`lease_expires_at`；API 传入，CLI 不传。
- `mark_waiting(...)` 接受可选的 `waiting_expires_at`；进入 waiting 时清空 `owner`、租约和心跳。
- `claim_waiting(...)` 把任务从 `waiting` 改成 `running` 时，同时清空 `waiting_expires_at`，写入新的 `owner`、`lease_expires_at`、`heartbeat_at`。
- `mark_completed` / `mark_failed` / `mark_cancelled` 清空 `owner`、租约、心跳和 waiting 过期时间。
- 所有转换必须按前置状态做条件更新：

  - 只有 `running` 能变 `completed` / `failed` / `waiting`；
  - 只有 `waiting` 能被 `claim` 为 `running`、被取消或被过期；
  - 已经是终态的任务不能被迟到的 worker 改回 `completed` 或 `waiting`。

  在内存实现里用锁保证；在 Postgres 里用 `UPDATE ... WHERE status = ...` 保证。转换方法应返回是否成功，worker 在终态转换失败时不能覆盖已有状态。

- 处理 `reconcile_running` 和 API 任务的关系：CLI 的“当前 session 对账”只能处理没有 owner/租约的 CLI 遗留任务，不能把 API 正在执行的有租约任务标失败。

### 3.2 租约心跳与清理

增加：

- `renew_lease(task_id, owner, now, new_expires_at) -> bool`：只允许 `status='running'` 且 `owner` 匹配时更新 `lease_expires_at`、`heartbeat_at`、`updated_at`。
- `reap_expired_leases(now) -> int`：把所有 `running` 且 `lease_expires_at IS NOT NULL AND lease_expires_at < now` 的任务标为 `failed`；清空租约字段；不自动重跑。无租约的 CLI 任务不处理。
- `expire_waiting(now) -> int`：把所有 `waiting` 且 `waiting_expires_at IS NOT NULL AND waiting_expires_at < now` 的任务标为 `expired`；清空等待过期时间。
- `cleanup_expired_idempotency(now) -> int`：删除过期的幂等记录。
- `ping() -> bool`：给 readiness 用。内存实现返回 True；Postgres 执行 `SELECT 1`，失败返回 False 或抛错由路由层转成 503。
- 任务列表页查询：按 session 查询，支持状态筛选、limit、cursor，返回按 `(created_at DESC, task_id DESC)` 稳定排序的结果。

清理器操作要跨租户/店铺扫描，不依赖某一个 session。

### 3.3 幂等记录的原子性

不要只做“先查幂等记录，再单独建任务”的两次调用。要求：

- 对 `chat`：**幂等记录插入和任务创建在一个原子操作里完成**。如果记录已存在：
  - hash 相同：返回已有任务，不创建第二个；
  - hash 不同：冲突。
- 对 `resume`：**幂等记录插入和 `claim_waiting` 在一个原子操作里完成**。如果记录已存在，同样按 hash 判断重放或冲突。
- 只有真正被受理的请求才写幂等记录；因为校验、容量、会话繁忙等被拒绝的请求不要留下记录，便于客户端用同一 key 重试。
- 重复 key 的并发请求必须只有一个真正创建/claim 成功。
- Postgres 用一个连接/事务加唯一约束实现；内存实现用现有锁实现。
- 建议在 `TaskStore` 上提供“按 key 查询 + 原子受理”的方法；不要让 API 层自己拼两个非原子调用。

请求 hash 的输入：

- `chat`：`question`、客户端传入的 `session_id`（没传就是 null；**不要把服务端生成的 session_id 放进 hash**）；
- `resume`：路径里的 `task_id`、`choice`；
- 不要包含 API Key、请求 ID、时间戳；
- 对内容做规范化后计算 SHA-256。

## 4. 执行层：租约、心跳、清理和等待过期

### 4.1 ExecutionService

在 `src/agent_app/api/execution.py` 中：

- 服务实例生成唯一 `owner_id`（主机名 + pid + 随机串即可），构造时记录。
- `submit_chat` 创建任务时写入 `owner` 和初始租约。
- `submit_resume` claim 任务时写入 `owner` 和初始租约。
- 每个后台任务启动一个心跳线程，按 `task_heartbeat_seconds` 定期 `renew_lease`；任务进入终态或 waiting 后停止。心跳线程必须是可停止、可 join 的，并在任务结束时清理。
- 在服务内增加清理器线程：
  - 启动时先执行一次清理，再周期性执行；
  - 每次执行：租约过期任务 → failed、等待过期任务 → expired、清理幂等记录；
  - 清理器异常不能让它退出，记录日志后继续；
  - 有明确的 start/stop 生命周期，`close()` 要停止线程。
- 清理器记录每个动作的数量，供日志/指标使用。
- 任务结束（completed / waiting / failed）时释放现有会话锁和并发名额，保持现有语义不变。

建议把定时器/时钟做成可注入参数，测试可以用假的 `now()` 或直接调用清理方法，不依赖真实 sleep。

### 4.2 TaskRunner 与等待 TTL

`src/agent_app/tasks/runner.py`：

- 给 `start` / `start_task` / `resume` / `resume_task` 增加可选的 `waiting_ttl_seconds` 参数（默认 0/None）。
- interrupt 后调用 `mark_waiting` 时，如 TTL > 0，写入 `waiting_expires_at = now + ttl`。
- API 执行服务传入 `task_waiting_ttl_seconds`；CLI 不传，保持原等待行为。
- 其余图调用、记忆写入逻辑不变。
- 注意状态条件转换：如果任务在 worker 执行期间已经被清理器标为 failed/expired，迟到的完成不能覆盖；worker 在写记忆前也应确认任务仍属于本次执行。本步不实现跨表事务，不要把自动重试引入，避免重复写记忆。

### 4.3 关闭

- 启动时：先校验档位、创建依赖和执行服务，执行一次启动清理，再开始接收请求。
- 关闭时：停止接收新任务 → 等待在途 future（现有超时；等待期间心跳必须继续续租）→ 停止清理器和心跳 → 关闭线程池 → 再关闭 MCP / checkpointer。
- 进程在任务中崩溃时：不再续租，租约到期后由新进程的清理器处理。
- 不要自动重跑过期任务；先标记失败。

### 4.4 CLI 兼容

- CLI 的任务没有租约，API 清理器不得处理它们。
- CLI 继续使用现有的 session 级对账，但必须排除带 owner/租约的 API 任务。
- 同一 session 不要同时跑 API 和 CLI；继续写进文档。

## 5. HTTP 契约

### 5.1 幂等 Header

- `POST /v1/chat`、`POST /v1/resume` **必须**带 `Idempotency-Key`，缺失或格式非法返回 422。
- Header 长度建议 1–128，允许的字符集写进 schema。
- 同一个调用方、同一个 endpoint、同一个 key：
  - 请求内容 hash 相同：返回同一个任务的当前快照，状态码仍返回 202；
  - hash 不同：409，错误码建议 `idempotency_conflict`。
- 幂等重放必须在容量检查、会话锁和活跃任务检查之前完成，不能因为服务繁忙就把重放请求变成 429/409。
- 如果并发竞态下的原子受理返回“已存在”，服务层要释放已经占用的并发名额和会话锁，不要提交第二次执行；按 hash 相同走重放、不同走冲突。
- 请求 key 已过期：按不存在处理；记录按 TTL 清理。
- 不要把 Idempotency-Key 写入日志正文。
- 这是对现有客户端的**有意破坏性变更**：所有现有 `POST` 调用、测试和 README 示例都要补上 Header。

### 5.2 任务查询

新增：`GET /v1/tasks?session_id=<id>&status=<status>&limit=<n>&cursor=<token>`。

- 需要 API Key，查询范围限制在当前 principal 的租户/店铺；
- `session_id` 必填；`status` 可选，值必须属于状态枚举；
- `limit` 默认 20，最大 100；
- `cursor` 是服务端生成的不透明字符串，按 `(created_at, task_id)` 倒序翻页；
- 响应：

```json
{"items": [任务快照], "next_cursor": null}
```

- 按创建时间倒序，任务时间相同时用 `task_id` 稳定排序；
- 非法 cursor、非法 limit、非法 status 返回 422。
- 保留现有 `GET /v1/tasks/{task_id}`。
- `waiting` 任务的 `waiting_expires_at` 必须在快照中可见。

### 5.3 状态与错误

- `expired` 状态可查询、可在列表筛选；`resume` / `cancel` 对 `expired` 返回 409 `invalid_task_state`。
- 现有错误信封不变。
- 新错误码只需：`idempotency_conflict`；其它复用已有码。
- 清理器把 running 标 failed 后，旧 session 应能重新发起 chat。

## 6. 可观测性

新增最小可观测能力，不引入 OpenTelemetry。

### 6.1 探针

- `/healthz` 不变：进程存活。
- 新增 `/readyz`：检查任务存储 `ping()`；成功 200，失败 503。它可以不鉴权。不要查询模型或 MCP。
- 生产档位无持久化会在启动阶段失败，不依赖 `/readyz` 兜底。

### 6.2 Prometheus 指标

新增依赖 `prometheus-client`（同步更新 `pyproject.toml` 和 `requirements.txt`；lock 按项目现有流程更新）。

新增 `GET /metrics`，使用 Prometheus 文本格式；建议用 API Key 保护，避免暴露运行信息。指标定义放在独立模块里，避免在 `api/main.py` 模块导入时重复注册导致 import 测试失败。

最小指标集合：

- HTTP 请求数和耗时：按 method、route 模板、status 分类；不要用带 task_id/session_id 的原始路径作为标签。
- 任务：受理数、按终态 status 的完成数、耗时 histogram。
- 清理器：lease 过期、waiting 过期、幂等清理的数量。
- 幂等：新建、重放、冲突的次数。
- 可选：当前在途执行数 gauge。

不要用 task_id、session_id、问题文本、API Key 作为标签，避免高基数或泄露信息。

### 6.3 日志

- 任务提交、开始、进入 waiting、完成、失败、被清理、等待过期，都记录固定字段：`event`、`task_id`、`request_id`、`status`，有 owner/耗时/操作名时一并带上。
- 清理器和心跳失败要记录原因类型与数量。
- 不记录问题原文、回答原文、Idempotency-Key 或 API Key。
- 本次不要求 JSON logging formatter；先保证字段固定、可被日志系统解析。

## 7. 改动文件

建议新增：

- `src/agent_app/tasks/migrations/002_task_reliability.sql`
- `src/agent_app/api/observability.py`（或 `metrics.py`，名称可调整）

修改：

- `src/agent_app/config.py`
- `src/agent_app/tasks/models.py`
- `src/agent_app/tasks/store.py`
- `src/agent_app/tasks/runner.py`
- `src/agent_app/api/execution.py`
- `src/agent_app/api/routes.py`
- `src/agent_app/api/schemas.py`
- `src/agent_app/api/main.py`
- `.env.example`、`README.md`
- `pyproject.toml`、`requirements.txt`（仅 `prometheus-client`）
- 相关 tests

不要修改：

- `graph/`、`memory/`、`semantic/`、`knowledge/` 的业务实现；
- `api/errors.py` 的既有错误信封；
- CLI 的默认行为，除了任务对账排除 API 租约任务。

## 8. 测试要求

全部新增测试用假 runner / 假模型 / 内存任务表；只有标记为 integration 的测试使用真实 Postgres，不调用真实 LLM、Weaviate、MCP。时间相关测试优先直接传 `now` 或注入时钟，不要依赖真实 sleep。

至少覆盖：

### 8.1 配置和迁移

- `APP_ENV=prod` + 内存任务表或 checkpointer 启动失败；
- `APP_ENV=prod` + 无 API Key 启动失败；
- `APP_ENV=dev` 仍可用内存模式；
- 新 migration 能在已有数据库上执行并成功；
- 新状态 `expired` 在内存和 Postgres 实现中都能写入/读取。

### 8.2 租约/清理

- 创建/claim 写入 owner 和租约；renew 只对 owner 匹配的 running 任务生效；
- 租约过期后清理器将其标为 failed，并清空租约；不自动重跑；
- 无租约的 CLI 任务不被 API 清理器处理；
- 心跳续租后任务不被误清理；
- 进入 waiting 时清空租约并写入 `waiting_expires_at`；
- waiting 过期后标为 `expired`，session 可以重新提问；
- 清理器启动时执行一次、定时执行、关闭时停止；
- 并发 reaper 重复执行不会破坏状态。

### 8.3 幂等

- 缺 Key 返回 422；同 key 同 payload 返回同一 task，不产生第二次执行；
- 同 key 不同 payload 返回 409 `idempotency_conflict`；
- 并发同 key 只创建一个任务/只 claim 一次；
- 幂等重放不占并发名额，不受 session_busy 影响；
- 幂等记录 TTL 到期后清理；过期 key 可按新请求处理；
- 失败/被拒的请求不留下记录；
- `/resume` 重放在任务完成后仍返回该任务，不重复执行。

### 8.4 状态机与查询

- 只有合法前置状态才能转换；failed/expired 不能被迟到 worker 改成 completed；
- 被清理的 running 不再永久阻塞 session；
- `GET /v1/tasks` 按 session 过滤、状态过滤、分页稳定、租户隔离；
- 非法 status / cursor / limit 返回 422；
- `waiting_expires_at` 在 waiting 快照中返回，其余状态为 null。

### 8.5 可观测

- `/readyz` 正常/数据库失败两种响应；
- `/metrics` 需要 API Key，返回包含任务、清理器、幂等、HTTP 指标；
- 日志包含 task_id / request_id / status，且不含 key / 问题 / 回答。

### 8.6 回归

- 现有 281 个单元测试和 38 个 Postgres 集成测试保持通过；
- CLI 的 `python -m agent_app` 行为不变（除任务对账排除 API 租约任务）；
- API 现有接口、鉴权、错误信封行为不回归；
- 现有 API 测试调用 `POST /v1/chat`、`/resume` 的位置全部补 `Idempotency-Key`；
- 现有 fake settings / fake deps 需要补新的配置字段与 store 能力；不要为了兼容旧测试而绕过生产校验或削弱原断言。

## 9. 验收

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration -q
```

验收标准：

- 内存模式 + `APP_ENV=dev` 可开发和测试；`APP_ENV=prod` 缺 Postgres 或 API Key 时启动失败。
- 重启后，租约过期的 running 任务能被清理为 failed，不再阻塞 session；waiting 任务能被查询、恢复，过期后变为 expired。
- 重复请求不会创建第二个任务或重复 claim。
- 旧 `running` 租约过期后 session 可重新使用；不自动重跑。
- 任务列表可按 session 稳定翻页。
- `/readyz` 反映数据库可用性；`/metrics` 有任务/清理/幂等指标；日志可追踪到 task_id。
- 现有 CLI、原有测试、API 核心契约不回归。
- 仍然不要启动多个 uvicorn worker。

## 10. 明确不做

- Celery / Redis / RQ / 独立 worker。
- 整体硬超时、运行中任务强制终止；等拆 worker 后做进程级超时。
- 自动重试或自动重跑过期/失败的任务（避免重复写记忆）。
- 多 API Key、多租户、JWT、权限体系。
- 跨进程会话锁、多 API 实例部署、分布式并发限制。
- SSE / WebSocket、前端、任务删除。
- 事务性保证记忆写入与任务终态的完全一致性（本步通过“不自动重跑”规避主要风险）。

## 11. 建议实施顺序

按下面的顺序提交，每一步都先跑现有测试，再进入下一步，不要一次性全改完再测：

1. **配置 + 数据模型 + migration + store 字段/方法**：先把 `APP_ENV`、新配置、迁移、Task 字段、`expired` 状态和清理查询能力落地，现有流程保持可用。
2. **租约/心跳/清理器/等待过期**：接入 `ExecutionService` 生命周期，打通 API 任务的创建、claim、waiting TTL、清理，以及 CLI 兼容过滤。
3. **幂等 + 任务列表 + 路由契约**：`Idempotency-Key`、原子受理、重放/冲突、列表分页；同步更新 API 测试与 README。
4. **可观测 + 收尾**：`/readyz`、`/metrics`、日志字段、依赖声明、文档，跑全量单元与集成测试。

如果时间有限，至少完成第 1、2 步；否则“可恢复”不成立。第 3 步是幂等保证，不能只做 Header 校验而不做持久化映射。
