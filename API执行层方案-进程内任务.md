# 第二阶段：API 进程内任务执行层（交给 Cursor）

> 目标：接口改成任务式，执行先放在 API 进程内，规模扩大后再换 worker。
> 不改图、记忆、语义、知识库的业务逻辑。不引入队列、Redis、Celery、SSE、多 worker。

## 0. 本步已经定下的设计

- 提交类接口立即返回 `202` 和 `task_id`，由进程内的有界线程池在后台执行；客户端轮询查询任务。
- 有界并发；满时返回 429，不堆积队列、不增加 `queued` 状态。
- 同一个 session 同一时刻只允许一个活跃任务；`running` 和 `waiting` 都算活跃。有活跃任务时新提问返回 409，客户端要先用 `/resume` 或 `/cancel` 处理原任务。
- 最小鉴权：单个静态 API Key，对应一个固定的租户 / 店铺 / 操作人。请求头 `X-API-Key`。租户、店铺、操作人不能从请求体传入。
- 执行仍在 API 进程内，所以只支持单个 uvicorn 进程；不要加 `--workers`。会话锁是进程内锁。
- 复用现有 `TaskRunner`、任务表、checkpointer、记忆。任务表状态不变，不新增 migration。
- 本步不做：任务列表、SSE/WebSocket、运行中任务取消、幂等键、多 API Key/多租户、跨进程会话锁、运行中任务重启对账。

## 1. 对外 HTTP 接口

所有业务接口都要求 `X-API-Key`，包括查询任务。`/healthz` 保持公开。

| 方法 | 路径 | 请求体 | 成功状态码 | 说明 |
|---|---|---|---|---|
| POST | `/v1/chat` | `question`，可选 `session_id` | 202 | 创建并提交任务；返回任务快照 |
| GET | `/v1/tasks/{task_id}` | 无 | 200 | 查询任务状态；完成时带 `answer`，等待时带 `interrupt` |
| POST | `/v1/tasks/{task_id}/resume` | `choice` | 202 | 提交口径选择并继续任务 |
| POST | `/v1/tasks/{task_id}/cancel` | 无 | 200 | 取消 waiting 任务 |

### 1.1 请求模型

- `ChatRequest`：`question: str`（去空白后非空）、`session_id: str | None`（可选，1–128 字符）。未传时服务端生成并返回。请求模型禁止多余字段，客户端传 `tenant_id` / `store_id` 等应得到 422。
- `ResumeRequest`：`choice: str`（去空白后非空）。
- 两个请求模型都使用 `extra="forbid"`。
- 路由全部使用普通 `def`，不要写 `async def` 调用同步的 `TaskRunner`、SQL 或模型。

### 1.2 任务快照

`TaskView` 是成功响应的 JSON。示例：

```json
{
  "task_id": "a1b2c3...",
  "session_id": "s-1",
  "status": "waiting",
  "question": "上月收入是多少",
  "answer": null,
  "interrupt": {
    "type": "metric_choice",
    "question": "检测到多个认证口径，请选择一个：",
    "options": []
  },
  "error": null,
  "created_at": "2026-12-17T10:00:00Z",
  "updated_at": "2026-12-17T10:00:01Z",
  "completed_at": null
}
```

- `status` 只能是 `running / waiting / completed / cancelled / failed`。
- `answer`：仅 `completed` 时有意义，其余为 `null`。
- `interrupt`：仅 `waiting` 时映射 `task.interrupt_payload`，其余为 `null`。
- `error`：仅 `failed` 时返回固定文案 `任务执行失败`；不要把任务表里的原始异常文本返回给客户端。
- 不返回 `tenant_id` / `store_id`。
- 时间字段由 Pydantic 自动序列化。
- 提交类接口返回受理时的任务快照，一般为 `running`；任务可能很快完成，客户端始终以 `GET /v1/tasks/{task_id}` 为准。

### 1.3 状态语义

- `POST /v1/chat`：创建 `running` 任务 → 后台执行 → `completed` / `waiting` / `failed`。
- `POST /resume`：`waiting` → 服务层先 claim 为 `running` → 后台执行 → `completed` / `waiting` / `failed`。
- `POST /cancel`：只允许 `waiting` → `cancelled`。`running` 不能被取消。
- `waiting` 任务不持锁，但算活跃任务，会阻止同一 session 发起新提问，直到它被 resume 或 cancel。
- 有活跃任务时，新提问返回 409，`details` 尽量带 `active_task_id` 和 `active_status`。

### 1.4 错误

继续使用现有错误信封：

```json
{"error": {"code": "...", "message": "...", "details": null, "request_id": "..."}}
```

统一用现有 `AppError` 抛出，错误处理器不用改。约定：

| 场景 | HTTP | code |
|---|---|---|
| API Key 缺失或错误 | 401 | `unauthorized` |
| 任务不存在 / 不属于当前租户店铺 | 404 | `not_found` |
| 会话有活跃任务，或会话锁被占用 | 409 | `session_busy` |
| resume/cancel 时任务状态不对 | 409 | `invalid_task_state` |
| 全局并发容量已满 | 429 | `too_many_requests` |
| 服务正在关闭 | 503 | `service_unavailable` |

- 参数校验错误沿用现在的 422 `validation_error`。
- 授权失败、任务不属于当前租户店铺都返回 404/401，不要泄露更多信息。
- `session_busy` 的 `details` 能拿到活跃任务时包含 `active_task_id`、`active_status`；拿不到时可以为 `null`。
- 后台任务失败不改写提交接口的返回；客户端通过轮询看到 `status=failed`。

## 2. 执行服务

新增 `src/agent_app/api/execution.py`，提供 `ExecutionService`。它是这一步的核心，路由不直接碰锁、线程池和任务状态。

### 2.1 职责

- 创建后台任务、提交线程池、管理并发名额和会话锁。
- 调用现有 `TaskRunner` 执行；调用 `TaskRunner.cancel` 取消 waiting 任务。
- 根据 `task_id` 查询任务，并校验租户/店铺。
- 处理启动/关闭时的线程池生命周期。
- 不直接解析 API Key，不直接处理 HTTP。

建议接口：

```python
class ExecutionService:
    def __init__(self, runner, task_store, *, max_concurrency: int, shutdown_timeout: float): ...

    def submit_chat(self, principal, request_id: str, question: str, session_id: str | None) -> Task: ...
    def submit_resume(self, principal, request_id: str, task_id: str, choice: str) -> Task: ...
    def cancel(self, principal, task_id: str) -> Task: ...
    def get_task(self, principal, task_id: str) -> Task: ...
    def close(self) -> None: ...
```

`principal` 里有 `tenant_id / store_id / operator_id`。`request_id` 用当前 HTTP 请求的 ID 构造 `RunContext`。

### 2.2 并发控制

- 使用 lifespan 管理的 `ThreadPoolExecutor`，线程数等于 `max_concurrency`。
- 用 `BoundedSemaphore` 做准入；拿不到名额立即抛 429，不进入队列。
- 一个任务从被接受到执行结束（完成 / 等待 / 失败）占用一个执行名额；进入 `waiting` 后释放。
- 不要用 FastAPI 的 `BackgroundTasks`，也不要每请求新建线程。
- 任务没有 `queued` 状态；准入通过就记为 `running`。

### 2.3 会话串行

- 用进程内字典按 `(tenant_id, store_id, session_id)` 管理会话锁；获取必须非阻塞，拿不到返回 409。
- 会话锁从提交前开始持有，直到后台线程执行结束；进入 `waiting` 后释放。
- 必须在持锁后再做活跃任务检查、任务创建 / claim，避免两个并发请求同时通过。
- 活跃任务 = 任务表中该 session 下状态为 `running` 或 `waiting` 的任务。
- `POST /v1/chat`：持锁后检查活跃任务，有则 409，否则创建任务并提交。
- `POST /resume`：持锁后重新读取目标任务；只允许目标为 `waiting`，且该 session 没有其它活跃任务。claim 成功后提交执行。
- `POST /cancel`：持锁后只允许取消 `waiting` 任务；`running` 返回 409。
- 锁表在释放后要清理，避免会话数无限增长。

### 2.4 提交流程

chat 的 `session_id` 从请求里取，未传则生成；resume 必须先按 `task_id` + 当前 principal 查出任务，拿到它的 `session_id`，查不到直接 404。之后统一按这个顺序：

1. 检查服务是否已关闭；已关闭抛 503。
2. 非阻塞获取全局执行名额；拿不到抛 429。
3. 非阻塞获取会话锁；拿不到释放名额并抛 409（`session_busy`）。
4. 检查活跃任务 / 校验任务状态；resume 必须在持锁后重新读取任务，防止并发状态变化。
5. 创建任务（chat）或 `claim_waiting`（resume）。
6. 将任务提交给线程池。
7. 成功提交后返回受理时的 `Task` 快照。
8. 任何环节失败都要释放已拿到的会话锁和名额；提交线程池失败的，任务标记为 `failed` 并返回 503。

后台线程的 wrapper 负责：

- 调用 `runner.start_task(...)` 或 `runner.resume_task(...)`。
- 捕获并记录异常；如果执行器没有正常把任务置为终态，补一次 `mark_failed`。
- 无论成功、waiting 还是异常，都在 `finally` 中释放会话锁和全局名额。
- 记录 `task_id`、最终状态、耗时；不要记录问题原文、回答原文、API Key。

`ExecutionService` 要能通过传入假 runner / 假 task store 做单元测试；业务测试不连真实模型和数据库。

### 2.5 关闭

- `close()` 幂等。关闭后新提交返回 503。
- 停止接收后，等待在途 future 最多 `shutdown_timeout` 秒；再关闭线程池。不要无限等待。
- Python 线程无法被强制终止；超时后记录仍未完成的任务即可，不要声称能立即终止正在调模型的线程。这是本阶段的已知限制，拆 worker 后再解决。
- lifespan 的关闭顺序：**先 `execution.close()`，再关闭 `mcp_host` / `checkpointer`**，否则后台线程可能在依赖关闭后继续运行。
- 某个 close 抛异常不应阻止后续资源释放；记录日志。

### 2.6 任务表存储

- 复用现有 `CHECKPOINTER` / `TASK_STORE` 配置，不修改默认值。
- 内存任务表（`NullTaskStore`）会被多个后台线程并发访问，需要加内部锁，保证线程安全。
- 如需重启后继续查询或恢复 waiting 任务，自行开启 `CHECKPOINTER=postgres` 和 `TASK_STORE=postgres`。
- 本步不做崩溃后 `running` 任务的对账 / 租约 / 心跳；拆 worker 时再补。
- 这一阶段只运行单个 uvicorn 进程；不要用 `--workers` 启动多个进程。

## 3. 现有代码改动

### 3.1 `TaskRunner` 拆出后台执行入口

文件：`src/agent_app/tasks/runner.py`

新增公开方法：

- `start_task(ctx, task_id, question, recall=True) -> TaskOutcome`：假定任务已经被创建为 `running`，执行图并做现有收尾。
- `resume_task(ctx, task_id, choice) -> TaskOutcome`：假定任务已经被 claim 为 `running`，执行图并做现有收尾。

保留现有 `start()` / `resume()` 行为：内部改成「先创建 / 校验并 claim，再调用新方法」。CLI 行为不变。失败时标记 `failed`、interrupt 时标记 `waiting`、完成时写记忆等逻辑不要改动。

API 服务只能调用 `start_task` / `resume_task` 来后台执行；不要在后台线程里调用会再次生成新 `task_id` 的 `start()`。

### 3.2 任务表

文件：`src/agent_app/tasks/store.py`

- 给 `TaskStore` 协议、`NullTaskStore`、`PgTaskStore` 增加按任务号查询的方法，统一命名为 `get_by_task_id(task_id, tenant_id, store_id) -> Task | None`，用于全局 `/v1/tasks/{task_id}`，不要求客户端再带 session。
- 查询必须过滤 `tenant_id` 和 `store_id`；没有匹配返回 `None`。
- `NullTaskStore` 的所有公开读写方法加 `RLock`（`RLock` 允许内部重入），保证 API 多线程访问安全。
- 不加字段、不加状态、不加 migration。

### 3.3 配置

文件：`src/agent_app/config.py`，增加并校验：

- `api_key: SecretStr | None = None`
- `api_tenant_id: str = "demo"`
- `api_store_id: str = "store-1"`
- `api_operator_id: str = "api"`
- `api_max_concurrency: int = 2`，必须 `>= 1`
- `api_shutdown_timeout: float = 10.0`，必须 `> 0`

`API_KEY` 为空时：服务仍能启动，`/healthz` 正常；所有业务接口返回 401。不要回退到匿名访问。启动时可以打一条 warning，但不能打印 Key。

### 3.4 鉴权

新增 `src/agent_app/api/security.py`：

- `Principal`（租户 / 店铺 / 操作人）。
- 从 `X-API-Key` 读取 Key，与配置值做常量时间比较；缺失或不匹配都返回 401（`AppError`）。
- 从配置构造固定 `Principal`；租户、店铺、操作人禁止从请求体读取。
- 不记录 Key，不在响应里回显 Key。
- 本步只支持单 Key；多 Key / 多租户以后再做。

### 3.5 请求/响应模型

新增 `src/agent_app/api/schemas.py`：`ChatRequest`、`ResumeRequest`、`TaskView`，以及 `Task -> TaskView` 的转换。规则见第 1 节。

### 3.6 路由

新增 `src/agent_app/api/routes.py`：

- 注册第 1 节的 4 个业务接口。
- 依赖注入获取 `Principal` 和 `ExecutionService`；鉴权和执行服务都可被测试替换。
- 路由保持很薄：解析请求、调用服务、返回 `TaskView`；不写锁和线程逻辑。
- 业务接口全部同步 `def`。
- 继续使用现有统一错误处理，不新建错误信封。

### 3.7 应用生命周期

修改 `src/agent_app/api/main.py`：

- lifespan 中创建 `ExecutionService`，放到 `app.state.execution`；同时设置 `app.state.settings = settings`，供鉴权依赖读取。
- 注册路由。
- 关闭时先关执行服务，再关 MCP / checkpointer。
- `create_app` 不读取配置、不启动线程；这些仍然只在 lifespan 中发生。
- 既有 `/healthz` 和请求 ID 行为不变。

### 3.8 文档与示例

- `.env.example` 增加 `API_KEY`、`API_TENANT_ID`、`API_STORE_ID`、`API_OPERATOR_ID`、`API_MAX_CONCURRENCY`、`API_SHUTDOWN_TIMEOUT`，并写清 `API_KEY` 为空时业务接口 401。
- `README.md` 更新 HTTP 部分：现在的“只提供探活”已经不成立；补充接口、鉴权头、轮询流程、单进程限制、进程内执行说明。
- 不改真实 `.env`（由使用者自己填 Key）。

**不要改**：`graph/`、`memory/`、`semantic/`、`knowledge/`、`tools/`、`skills`、`mcp`、`__main__.py`、`api/errors.py`、`pyproject.toml`、`requirements.txt`。不新增依赖。

## 4. 测试

全部用假 runner / 假依赖，不连真实模型、Postgres、Weaviate、MCP，也不依赖本地 `.env`。需要线程等待时用 `threading.Event`，不要用固定 `sleep`，避免 flaky。

### 4.1 执行服务测试

至少覆盖：

- 提交 chat 后立即返回 `running` 任务快照，后台确实在另一条线程执行。
- 执行完成后任务变为 `completed`，answer 写入任务表。
- 执行到 interrupt 时任务变为 `waiting`；此时同 session 新 chat 返回 409，并带活跃任务信息。
- 同一 session 已有 running 任务时，再提交 chat 返回 409；不同 session 可并发（在容量允许时）。
- 全局并发上限为 1 时，不同 session 的第二个任务返回 429；第一个结束后再提交可以成功。
- resume 等待中的任务：claim 为 running、后台执行、最终完成；重复 resume 返回 409；非 waiting 状态返回 409。
- cancel waiting 成功；cancel running 返回 409。
- 后台执行抛异常时任务变为 `failed`，服务仍可接受后续任务，且错误原文不出现在 API 视图中。
- 服务关闭后新提交返回 503；关闭会等待在途任务（不超过超时时间）。
- 失败的准入（409/429）不产生任务行；资源（名额、会话锁）被正确释放。

### 4.2 路由 / 任务表测试

- `/healthz` 不需要 API Key。
- `/v1/chat` 缺 Key / 错 Key 返回 401；正确 Key 通过；请求体带 `tenant_id` 或 `store_id` 返回 422。
- chat → 202 / 任务快照；GET 查询状态；completed / waiting / failed 三种视图字段正确。
- 405 等其他现有错误行为不回归。
- `get_by_task_id` 只返回当前租户店铺的任务；跨租户/跨店铺按 404 处理。
- 任务表内存实现在多线程下的基本并发访问不丢数据。

### 4.3 现有测试

- `tests/test_api_skeleton.py` 的假 deps / settings 需要补上新的 API 配置字段和可用的 task_store；不要削弱原来的断言。
- 现有的 `TaskRunner.start/resume` 测试必须全部通过，证明 CLI 行为没有变化。
- 新增 `tests/test_api_tasks.py`、`tests/test_execution_service.py`（名字可调整）。
- 测试结束时关闭所有 `ExecutionService`，避免遗留线程。

## 5. 验收

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

验收标准：

- 原测试全部通过，新测试全部通过。
- 不新增依赖，不改任务表 schema，不改现有 CLI。
- `/v1/chat`、`/v1/tasks/{id}`、`/resume`、`/cancel` 按上面约定工作。
- 401 / 404 / 409 / 429 / 503 使用统一错误信封。
- 后台执行失败不会泄漏异常原文或 API Key。
- 关闭服务时先等任务执行器，再释放 MCP / checkpointer。
- 仍然只支持单进程；README 明确写不能用多个 uvicorn worker。

## 6. 明确不做

- Celery / Redis / RQ / 独立 worker 进程。
- SSE / WebSocket / 流式输出。
- 多个 API Key、多租户、JWT、用户体系。
- 幂等键、任务列表、任务删除、运行中任务取消。
- 分布式会话锁、多实例共享锁。
- 崩溃后 running 任务的对账 / 租约 / 心跳。
- 超出并发上限的排队；满就拒绝。
