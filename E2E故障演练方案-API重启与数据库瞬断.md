# 真实进程故障演练方案：API 重启、幂等、强杀、数据库瞬断、并发上限

> 给 Cursor 的实现说明。目标是验证以下能力在真实进程和真实 Postgres 下成立，而不是只靠单元测试里的 FakeStore：
>
> - waiting 任务在 API 重启后仍能查询并 `/resume` 完成
> - running 任务被强杀后，重启时租约到期被清理为 failed，同一 session 可继续提问
> - 同一 Idempotency-Key 在重启前后都返回同一个任务
> - Postgres 连接短时中断后，心跳能恢复续租，任务不误判失败
> - 并发达到上限返回 429，容量释放后能继续执行
>
> 约束：单个 uvicorn 进程；真实 Postgres；LLM 使用本地 OpenAI-compatible 假服务，不调用真实模型；不引入新的 Python 依赖；不改任务接口契约。

## 0. 先修两个前置问题

### 0.1 Checkpointer 改为连接池，并给数据库池加健康检查

当前 [runtime.py](src/agent_app/checkpoint/runtime.py) 给 `PostgresSaver` 传的是一条 `psycopg` 长连接。Postgres 断连或重启后，这条连接会失效，后续 checkpoint 操作会失败，任务会被误判为 failed，无法满足第 4 条验收标准。

要求：

1. `build_checkpointer` 的 postgres 分支改用 `psycopg_pool.ConnectionPool`：
   - `min_size=1`、`max_size` 用一个小值，例如 4；
   - 保留现有参数语义：`autocommit=True`、`prepare_threshold=0`、`row_factory=dict_row`；
   - 将 `ConnectionPool` 传给 `PostgresSaver`。当前安装版本的 `PostgresSaver` 支持 `ConnectionPool`，`pipe` 保持 `None`；
   - schema 创建、`saver.setup()` 和关闭都通过 pool 进行，关闭回调改为 `pool.close()`；
   - `CheckpointerRuntime` 对外接口不变。
2. **`search_path` 必须对池里的每个连接生效**，不能只在一条连接上执行一次 `SET`。可以为 pool 配置连接参数或连接初始化回调，确保每条连接都使用 `CHECKPOINT_SCHEMA` + `public`。否则不同连接可能把 checkpoint 表写到 public。
3. 所有使用 `ConnectionPool` 的数据库池都应做同一件事：创建池时传入连接健康检查，例如 `check=ConnectionPool.check_connection`。至少覆盖：
   - checkpointer pool
   - `PgTaskStore`
   - 长期/短期记忆池
   - 语义层 `PgRunner`
   - 如有启用知识库，则其 Postgres 池
   当前这些池没有配置 `check`；数据库短断连后，池可能把一条已断开的空闲连接交给下一次查询，导致某个任务节点偶发失败。健康检查会让池丢弃坏连接并重建。
4. 不改变现有 migration、表结构、配置文件字段。

验证：

- 现有集成测试全部通过。
- 增加/编写一个断连回归测试：终止池内连接后，再次 checkpoint 读写应能成功；e2e 的 B4 也会验证。
- B4 必须在 checkpointer 使用连接池后才能作为“任务不误判失败”的依据。

### 0.2 让 tasks 日志真正可见，并补 replay 的 request_id

当前用 `uvicorn agent_app.api.main:app` 启动时，uvicorn 默认配置没有 root logger handler；`agent_app.api` 的 INFO 日志（例如 `task_submit`、`task_start`、`task_waiting`、`task_completed`）可能完全看不到。验收要求日志能追 `task_id`/`request_id`，因此不能依赖 uvicorn 默认值。

要求：

- 新增一份 uvicorn JSON 日志配置，例如 `deploy/uvicorn-logging.json`：
  - root logger 使用 StreamHandler，级别 INFO；
  - `agent_app` / `agent_app.api` INFO 可输出；
  - uvicorn 日志保留，注意 `propagate` 避免重复；
  - `disable_existing_loggers: false`；
  - 建议格式包含时间、级别、logger 名、消息。
- E2E 启动 API 时显式传 `--log-config deploy/uvicorn-logging.json`；README 里的 API 启动示例也同步使用它。
- 日志中继续使用现有的 key=value 风格，不记录 API Key、数据库密码、问题正文。
- 目前 `ExecutionService._replay` 的日志是 `request_id=-`，在 [execution.py](src/agent_app/api/execution.py) 里。改成：
  - `_replay` 接收当前请求的 `request_id`，日志记录真实的 `request_id`；
  - `accept_chat` / `accept_resume` 返回 `kind == "replay"` 的分支也补一条 replay 日志，带当前 `request_id` 和 `task_id`；
  - 这样 B3 在重启前后的重放请求可以按 request_id 追踪。
- 清理器目前只记录回收数量，不逐任务记录；B2 的失败可以用“原进程的 task_start 日志 + 新进程任务查询”定位。若之后要求失败瞬间也逐任务记日志，再单独扩展 store/reaper 的返回结构，不在本次范围。

示例配置（字段可以按项目风格调整）：

```json
{
  "version": 1,
  "disable_existing_loggers": false,
  "formatters": {
    "default": {
      "format": "%(asctime)s %(levelname)s %(name)s %(message)s"
    }
  },
  "handlers": {
    "default": {
      "class": "logging.StreamHandler",
      "formatter": "default",
      "stream": "ext://sys.stderr"
    }
  },
  "root": {"handlers": ["default"], "level": "INFO"},
  "loggers": {
    "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": false},
    "uvicorn.error": {"level": "INFO"},
    "uvicorn.access": {"handlers": ["default"], "level": "INFO", "propagate": false}
  }
}
```

## 1. E2E 测试架构

### 1.1 目录与文件

建议新增：

- `tests/e2e/fake_llm.py`：本地假 LLM HTTP 服务
- `tests/e2e/harness.py`：启动/杀死/重启 API、HTTP 调用、轮询、日志、数据库故障注入
- `tests/e2e/conftest.py`：fixtures、跳过条件、测试库/种子数据
- `tests/e2e/test_failure_drill.py`：5 个场景测试
- `deploy/uvicorn-logging.json`：日志配置
- README 增加“真实进程故障演练”段落

修改：

- `src/agent_app/checkpoint/runtime.py`
- 各个 Postgres ConnectionPool 创建处，补 `check`
- `src/agent_app/api/execution.py`，补 replay 的 request_id 日志
- `pyproject.toml`：注册 `e2e` marker，并让默认单测排除 e2e

不新增依赖；HTTP 调用用项目已有 `httpx`，数据库故障注入用已有 `psycopg`。

### 1.2 测试定位

- 这些测试必须启动真实的 `uvicorn` 子进程，不能使用 `TestClient` 或把 `ExecutionService` 放进测试进程。
- 使用真实 Postgres，设置 `APP_ENV=prod`、`TASK_STORE=postgres`、`CHECKPOINTER=postgres`、非空 `API_KEY`。
- 只替换 LLM：API 的 `LLM_BASE_URL` 指向本地假服务，`LLM_API_KEY` 用假值。
- 测试标记 `@pytest.mark.e2e`；默认 `pytest -q` 不跑。
- 这些测试会断开测试库全部 API 连接，**必须串行运行**；不要开 pytest-xdist 并行，也不要和其它测试共用同一个测试库。

### 1.3 测试数据库

- 测试只读取显式环境变量 `E2E_POSTGRES_DSN`，不自动回退到 `.env` 里的 `POSTGRES_DSN`。
- `E2E_POSTGRES_DSN` 未设置时，e2e 测试 skip，并给出清晰提示。
- 必须使用专用测试数据库，例如 `agent_e2e`，不能指向生产库。测试会写入任务、checkpoint、记忆，并覆盖 `demo/store-1` 的语义样例数据。
- 测试框架不负责创建数据库本身，README 给出一次性创建命令和使用示例。
- DB 用户需要创建表/模式的权限，以及 `pg_terminate_backend` 权限（执行连接故障注入、B4 需要）。
- 使用 `seed_fixture` 或现有 `seed_semantic_demo.py` 的逻辑为 `semantic_demo` 建表并灌样例。B1 用 `demo/store-1`，测试只断言任务能完成，不依赖“上个月”具体数值；如果未来要断言数值，再为当前时间窗单独造数据。

### 1.4 测试启动 API 所需环境

每次启动 API 进程都显式设置以下环境（环境变量优先级高于 `.env`）：

| 变量 | 值 |
|---|---|
| `APP_ENV` | `prod` |
| `TASK_STORE` | `postgres` |
| `CHECKPOINTER` | `postgres` |
| `POSTGRES_DSN` | 测试 DSN |
| `CHECKPOINT_DSN` | 测试 DSN |
| `API_KEY` | 测试用固定值，如 `e2e-api-key` |
| `API_TENANT_ID` | `demo` |
| `API_STORE_ID` | `store-1` |
| `API_OPERATOR_ID` | `e2e` |
| `API_MAX_CONCURRENCY` | `1`（B5 需要） |
| `TASK_LEASE_SECONDS` | `6` |
| `TASK_HEARTBEAT_SECONDS` | `2` |
| `TASK_REAPER_INTERVAL_SECONDS` | `1` |
| `TASK_WAITING_TTL_SECONDS` | `300` |
| `TASK_IDEMPOTENCY_TTL_SECONDS` | `3600` |
| `LLM_PROVIDER` | `deepseek`（代码只支持这个 provider） |
| `LLM_MODEL` | `deepseek-flash` |
| `LLM_BASE_URL` | `http://127.0.0.1:<stub-port>/v1` |
| `LLM_API_KEY` | `e2e-stub-key` |
| `LLM_TIMEOUT` | `30` |
| `LLM_MAX_RETRIES` | `0` |
| `SEMANTIC_ENABLED` | `true` |
| `INTERRUPT_ENABLED` | `true` |
| `SEMANTIC_DIR` | 空字符串，强制使用包内 YAML |
| `MCP_CONFIG` | 空字符串，禁止外部 MCP |
| `EMBEDDING_ENABLED` | `false` |
| `PYTHONUNBUFFERED` | `1` |
| `PYTHONIOENCODING` | `utf-8` |

启动命令：

```text
<venv-python> -m uvicorn agent_app.api.main:app --host 127.0.0.1 --port <port> --log-config deploy/uvicorn-logging.json
```

不使用 `--workers`、`--reload`。日志同时捕获 stdout/stderr 到文件，方便断言和失败时打印。

### 1.5 假 LLM 服务

- 使用标准库 `http.server.ThreadingHTTPServer` 或等价实现，绑定 `127.0.0.1:0`，避免新依赖。
- 实现 `POST /v1/chat/completions`，返回非流式 OpenAI ChatCompletion JSON，例如：

```json
{
  "id": "chatcmpl-e2e",
  "object": "chat.completion",
  "created": 0,
  "model": "deepseek-flash",
  "choices": [
    {
      "index": 0,
      "message": {"role": "assistant", "content": "E2E_STUB_OK"},
      "finish_reason": "stop"
    }
  ],
  "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
}
```

- 不返回 tool_calls。通用问题会正常结束，指标回答也会直接取文本。
- 提供服务级方法：
  - `hold_next()`：让下一次模型调用停在 handler 内，直到 `release()`；
  - `wait_active(timeout)`：等待那次调用到达；
  - `release()`：放行；
  - `request_count`：用于幂等重放后确认没有新的 LLM 调用。
- 捕获客户端被杀后写回响应导致的断管异常；测试结束时释放阻塞请求并关闭 server。
- 必须确认 API 的请求确实发到了本地 stub，而不是真实模型。

### 1.6 API 进程管理

`harness` 至少封装：

- `start()`：启动子进程，等待 `/healthz` 和 `/readyz` 成功；进程异常退出时把日志尾部作为错误信息。
- `kill()`：强杀并等待退出。Windows 用 `Popen.kill()`；不要用 `shell=True`。
- `restart()`：先 kill 旧进程，再用新端口启动；**每次重启都沿用同一个测试库**，API 日志追加到同一文件。
- `base_url`、`headers`（`X-API-Key`）、任务轮询辅助方法。
- HTTP 辅助：`chat(question, session_id, idem_key)`、`resume(task_id, choice, idem_key)`、`get_task(task_id)`、`list_tasks(session_id)`、`wait_task(task_id, expected_status, timeout)`。

重启用新端口，避免 Windows 上的端口 TIME_WAIT 影响下一轮测试。

### 1.7 日志断言

- 每个测试保留自己的 API 日志文件。
- `waiting`、`started`、`completed`、`failed` 等任务日志均带 `task_id` 和 `request_id`。
- 测试用响应头 `X-Request-Id` 记录每次请求的 ID，断言对应 `task_id` 的事件日志里能找到它：
  - B1：waiting 事件（第一进程）和 resume 后的 start/completed 事件（第二进程）；
  - B2：强杀前的 start 事件（第一进程）；
  - B3：首次 completed 事件和新进程中的 replay 事件（使用补上的 replay request_id）；
  - B4：完成后的事件；
  - B5：成功任务的事件。
- 不在日志断言中依赖清理器的逐任务日志；当前清理器是汇总日志。

## 2. 五个场景

所有测试使用唯一的 session_id 和 Idempotency-Key。测试结束保证对应任务处于终态。

### B1：waiting 任务跨重启

1. 启动 API（测试库已灌语义样例）。
2. `POST /v1/chat`：question 使用 `"收入"`（或确保产生多个指标的同类问法），session 唯一，Idempotency-Key 唯一。
3. 轮询任务直到 `waiting`，确认 `interrupt` 非空。
4. 记录 task_id 和等待请求的 request_id。
5. **kill** API 进程，确认退出。
6. 用同一 DB 重启 API，等待 ready。
7. `GET /v1/tasks/{task_id}`：状态仍为 `waiting`。
8. `POST /v1/tasks/{task_id}/resume`，choice 使用 `"revenue.signed"`（一个候选 metric_id），带新 Idempotency-Key。
9. 轮询直到 `completed`，确认 answer 有内容。
10. 日志中能按 task_id 找到原 waiting 日志、resume 的 start/completed 日志，且分别带对应 request_id。

注意：`TASK_WAITING_TTL_SECONDS` 要大于整个测试时长；不要等 TTL 过期。

### B2：running 任务强杀后恢复

1. 配置 API 为短租约：`lease=6s`、`heartbeat=2s`、`reaper=1s`。
2. `stub.hold_next()`，提交普通问题（如 `"你好，E2E 强杀测试"`），session A。
3. 轮询到 `running`，等待 stub 的 `wait_active()`，确认任务正在模型调用中。
4. **kill** API 进程，确认退出。
5. 用同一 DB 重启 API，等待 ready。
6. 轮询任务，直到状态变为 `failed`；截止时间要大于 lease + 若干 reaper 周期（建议 20s）。
7. 释放 stub 的阻塞请求。
8. 同一 session A 使用新的 Idempotency-Key 再次 `POST /v1/chat`，应返回 202（不能因为旧任务卡住而返回 session_busy），并最终 `completed`。
9. 断言旧任务没有被新进程执行成完成，session 可再次使用；没有重复任务。
10. 日志中从第一进程的 start 日志能找到 task_id/request_id；任务查询能确认旧任务最终 failed。

### B3：同一个 Idempotency-Key 跨重启

1. 启动 API，提交普通问题（session、key、body 固定），等待 `completed`。记录 task_id、首次 request_id、stub 的 `request_count`。
2. kill API，重启，等待 ready。
3. 用**相同 body、相同 session_id、相同 Idempotency-Key** 再 `POST /v1/chat`。
4. 应返回 202，返回的 task_id 必须与首次相同。
5. 断言：
   - 任务表/session 任务列表仍只有一个该任务；
   - stub 的 `request_count` 没有因为重放增加（没有再次调用 LLM）；
   - 日志中有新进程的 replay 事件，带首次 task_id 和本次 request_id（依赖 0.2 的 replay 日志修复）。
6. 首次任务已经 completed，所以重放不会重新执行，也不会把任务改回 running。

注意：请求 body 的 `question` 和 `session_id` 必须完全一致，幂等 hash 才会相同。

### B4：Postgres 连接短断后恢复

前置：0.1 的连接池与健康检查已经完成。

1. 启动 API；`stub.hold_next()`；提交普通问题，等待任务 running 和 stub active。
2. 通过同一测试库的额外数据库连接执行：
   - 查询当前数据库中除自己之外的 API 连接 backend pid；
   - `SELECT pg_terminate_backend(pid)` 终止这些连接（会打断 API 的所有连接池，包括 checkpointer）。
   - 不要终止测试自己的管理连接；测试库必须是专用库。
3. 等待至少 2 个 heartbeat 周期（可配为 3~4s），但不要超过 lease 过期时间。
4. 通过 API 或直接数据库查询验证：
   - 任务仍为 `running`；
   - 任务的 `heartbeat_at` 已经推进，`lease_expires_at` 不早于当前时间；
   - 若 API 日志出现 `task_heartbeat_error`/`task_reap_error`，说明异常被捕获且系统继续运行，这是允许的。
5. 释放 stub，等待任务最终 `completed`，不能变成 failed。
6. 断言 checkpointer 写入、memory 写入、任务 mark_completed 都能在重连后工作。
7. 日志中有任务完成事件及 task_id/request_id。

说明：

- 这个自动化场景是**连接级瞬断**（终止所有 API 数据库连接），不停止 Postgres 服务。它专门验证心跳/连接池恢复，CI 可重复、无需 Docker 控制。
- 如果想演练真正的容器停止/启动，按第 4 节的“容器级加强演练”手动做一次；不要停止共享的开发数据库。
- 失败时优先检查：checkpointer 是否仍为单连接、池是否没有 `check`、是否把管理连接也杀掉了、outage 是否超过 lease。

### B5：并发上限 429 与恢复

1. API 配置 `API_MAX_CONCURRENCY=1`。
2. `stub.hold_next()`，提交 session A 的普通问题，等待 running 且 stub active；第一个任务持有唯一的执行名额。
3. 用另一个 session B、不同 Idempotency-Key 提交普通问题。
4. 应返回 429，错误码 `too_many_requests`；session B 不应产生任务（`GET /v1/tasks?session_id=B` 没有任务）。
5. 释放 stub，等待 A 任务 `completed`，确认执行名额释放。
6. 用 session B 再次提交（可用新 key），应返回 202 并最终 `completed`。
7. 断言两个成功任务都在终态，没有任务永久 running/waiting；日志可追踪。

## 3. 标记、运行方式和 README

- 在 `pyproject.toml` 注册 `e2e` marker，并把默认 addopts 改为排除 integration 和 e2e：
  - `addopts = "-m 'not integration and not e2e'"`
  - markers 增加 `e2e: 需要真实 API 进程、Postgres 和本地假 LLM`
  - 现有 `pytest -m integration` 方式保持可用。
- 命令：

```powershell
# 默认单元测试，不跑 e2e
.\.venv\Scripts\python.exe -m pytest -q

# Postgres 集成测试
.\.venv\Scripts\python.exe -m pytest -m integration -q

# 真实进程故障演练，必须串行
$env:E2E_POSTGRES_DSN = "postgresql://<user>:<password>@127.0.0.1:5432/agent_e2e"
.\.venv\Scripts\python.exe -m pytest -m e2e -q
```

- README 补充：
  - 需要一个**专用测试库**；示例如何用现有 Docker Compose 的 Postgres 创建测试库（使用参数，不写死密码）；
  - 测试会写入任务/记忆，并覆盖 `demo/store-1` 语义样例；
  - 测试会终止测试库中 API 的连接，必须串行；
  - 测试只替换 LLM，启动真实 uvicorn 和真实 Postgres，设置 `APP_ENV=prod`；
  - 日志用 `--log-config deploy/uvicorn-logging.json`，否则 app INFO 日志可能不可见；
  - 失败时如何查看保留的 API 日志位置。

## 4. 可选：容器级 Postgres 停止/启动

这不是默认自动化套件的一部分，但建议发布前演练一次：

- 使用**专用 E2E Postgres 容器**，不要对共享的 `agent-memory-pg` 操作；
- 把 API 的 `TASK_LEASE_SECONDS` 调大（例如 12~15s，heartbeat 3~4s），停止容器约 1~2 秒后启动，确保停顿小于租约；
- 运行 B4 的控制流，确认心跳恢复、任务最终 completed；
- 该演练同样依赖 0.1 的连接池和健康检查修复；
- 测试 DB 必须能在重启后重新连接，应用进程不被重启。

## 5. 验收标准

- `pytest -q` 和 `pytest -m integration -q` 全绿。
- 配置专用 `E2E_POSTGRES_DSN` 后，`pytest -m e2e -q` 5 个场景全部通过，且能重复运行。
- B1 waiting 跨重启可完成；
- B2 强杀后旧任务清理为 failed，session 可重新提交；
- B3 相同 key 跨重启返回同一 task，且没有新执行；
- B4 连接瞬断后心跳继续续租，任务最终 completed；
- B5 并发满返回 429，释放后可继续；
- 每个场景都能在日志中按 task_id/request_id 定位关键事件；
- 测试过程中没有调用真实 LLM、没有 `--workers`、没有外部 MCP/Weaviate 依赖。

## 6. 明确不做

- 不引入 worker/队列、多进程 API、分布式锁；
- 不改变任务接口、幂等字段、CLI 正常行为；
- 不重试已 failed 任务；
- 不做整体硬超时；
- 不把测试库自动指向生产或开发库；
- 不修改清理器的返回结构来增加逐任务日志（后续如需要再单独做）。
