# API 修复方案：取消任务竞态、并发幂等、指标语义

> 给 Cursor 的实施说明。基于当前命令行 + FastAPI + 任务状态机的实现。
> 目标：修复三个已知问题，不拆 worker、不改数据库 schema、不新增依赖，仍保持单 uvicorn 进程。

当前基线（最近验收）：

- 单元测试 301 passed
- Postgres 集成测试 39 passed
- 已知问题：取消与清理器竞态、并发同 key 幂等窗口、指标语义和 in-flight 时序

## 1. 取消任务与清理器竞态

### 问题

当前调用路径：

1. [execution.py](src/agent_app/api/execution.py) 的 `cancel` 先读任务，判断 `status == "waiting"`；
2. 再调用 `TaskRunner.cancel`；
3. [runner.py](src/agent_app/tasks/runner.py) 再读一次任务、再判断 waiting，然后调用 `TaskStore.mark_cancelled`。

清理器可能在两次读取之间把任务从 `waiting` 改成 `expired`。此时会变成：

- `TaskRunner.cancel` 或它的前置检查抛 `RuntimeError`；
- API 没有统一错误映射，接口可能返回 500；
- 正确结果应该是 409 `invalid_task_state`，任务已过期，不再允许取消。

### 实现要求

取消状态转换必须以 `TaskStore.mark_cancelled` 的原子条件更新为唯一依据：

- `mark_cancelled` 本身已经只在 `status='waiting'` 时成功，并返回是否转换成功；直接使用这个返回值。
- API 的 `ExecutionService.cancel` 不要在取消前做“先查 waiting”的前置判断，也不要再调用会二次检查的 `TaskRunner.cancel` 来完成 API 状态转换。
- 建议给 `TaskRunner` 增加一个原子取消方法（名称可调整），例如：
  - 调用 `self.task_store.mark_cancelled(ctx, task_id)`；
  - 只有返回 True 时才删除 checkpoint/thread；
  - 返回是否成功；不要在内部先读状态再判断。
- `TaskRunner.cancel` 保留给 CLI，但内部也应该基于同一个原子方法实现，避免 CLI 和 API 有两套状态判断逻辑：
  - 原子取消失败后，再查一次任务，任务不存在抛现有“任务不存在”；
  - 状态不是 waiting 抛现有“只支持取消 waiting 任务”；
  - 正常成功路径行为保持不变。
- `ExecutionService.cancel` 的流程：
  1. 持有 session 锁；
  2. 调用原子取消方法；
  3. 成功：读取并返回 `cancelled` 任务；
  4. 失败：重新读取任务；不存在 -> 404，已 expired/其他状态 -> 409 `invalid_task_state`；
  5. 不要把这个分支映射成 500。
- 只有取消真正成功时才删除 checkpointer 中的 thread。
- 清理器不需要加 session 锁；最终以 store 的条件更新结果为准。

### 回归测试

- 模拟“清理器先赢”：在取消前把 waiting 任务置为 expired，调用 API cancel 必须返回 409，不是 500。
- 更推荐再加一个可控的竞态测试：用测试 store 在 `mark_cancelled` 被首次调用时模拟 reaper 把任务改成 expired 并返回 False；API 必须得到 409。
- 正常取消 waiting 仍然返回 200/cancelled，并删除 checkpoint。
- 任务不存在仍为 404；running 任务取消仍为 409。
- 现有 CLI 取消测试保持通过。

## 2. 并发同 Idempotency-Key 的窄窗口 409

### 问题

当前流程是先做一次早期幂等查询，未命中后再获取并发名额、session 锁、检查活跃任务，最后才在 store 中原子写入幂等记录。

两个相同 key 的请求同时到达时：

1. 两者早期查询都没看到记录；
2. 第一个请求持有 session 锁并开始受理；
3. 第二个请求在 session 锁或活跃任务检查处得到 409；
4. 它还没有走到幂等记录写入/重放分支。

结果是：没有重复执行，但同一 key 的并发请求没有稳定返回同一个任务。

### 实现要求

在 API 进程内增加一个按幂等键的锁/闸门，保证同一 key 的受理流程串行：

- 锁的 key 至少包含：`tenant_id`、`store_id`、`operator_id`、`endpoint`（chat/resume）、`idempotency_key`。
- `submit_chat` 和 `submit_resume` 的顺序：
  1. `_ensure_open()`；
  2. 获取该幂等 key 的锁；
  3. 计算请求 hash；
  4. 早期幂等查询；
  5. 未命中才获取并发名额、session 锁，做活跃任务/状态检查；
  6. 调用 store 的原子 `accept_chat` / `accept_resume`；
  7. 提交执行或返回结果；
  8. `finally` 释放幂等 key 锁。
- 早期幂等查询、准入判断和幂等记录写入必须都在同一个 key 锁保护范围内，不能只包住查询或只包住写入。
- 锁在任务提交成功后即可释放，不要持有到后台任务执行结束。
- 同一 key 的并发请求在锁释放后应命中已有的幂等记录，返回同一个任务，不再走到 session_busy。
- 相同 key、不同请求内容仍然返回 409 `idempotency_conflict`。
- 第一个请求被拒绝（例如 429、session_busy）且没有写入幂等记录时，锁要正常释放，第二个请求可以继续尝试。
- 锁表的 map 需要在没有使用者时清理，避免按 key 无限增长。可使用带引用计数的 keyed lock；不要留下无人释放的锁。
- 当前只支持单 uvicorn 进程；这个锁是进程内锁，不要把它写成跨进程保证。README 已说明多 worker 不在范围内；可补充一句“幂等并发重放依赖单进程锁”。

### 回归测试

必须包含一个确定性的并发测试，而不是只重复跑现有并发测试：

- 用可控 store 或测试钩子，让第一个请求在持有 key 锁期间停在 `accept_chat` / `accept_resume` 内部；
- 启动第二个相同 key、相同 payload 的请求；
- 释放第一个请求；
- 断言两个请求都成功返回同一个 `task_id`，没有 409，没有第二个任务，后台执行只发生一次。
- 另测：并发不同 payload 使用同一 key，只有一个被受理，其余返回 409 `idempotency_conflict`。
- 另测：第一个请求因无法受理（例如容量满）失败后，锁释放，同一 key 后续可以重新受理。

## 3. 指标语义与 in-flight 时序

### 当前问题

- `agent_tasks_finished_total{status}` 把 `waiting` 也算作“任务完成”；但 waiting 是暂停态，不是终态，而且 resume 后会产生第二次执行。
- `agent_tasks_in_flight` 在 `_submit` 之后才增加；线程池中的任务可能在增加前就已经完成，导致 gauge 短暂或持续不准确。
- “执行结束次数”和“任务终态数量”混在同一个指标里。

### 指标定义

本方案明确区分两层：

**执行层（每次 worker run 一次）**

- `agent_task_executions_total{outcome}`：counter，`outcome` 取值 `completed`、`waiting`、`failed`。
  - waiting 是合法的执行结果，表示本轮执行在 interrupt 处暂停；
  - 同一任务多次 resume 会有多条执行结果，这是设计如此。
- `agent_task_execution_duration_seconds`：histogram，按一次执行统计耗时。
- `agent_task_executions_in_flight`：gauge，当前本进程正在执行的 worker run 数；
  - 在 `_run` 开始调用 runner 前加 1；
  - 在 `_run` 的 finally 中无论 completed、waiting、failed 都减 1；
  - 它不等于任务总数，也不包含 waiting 任务。

**任务层（按任务状态）**

- `agent_tasks_accepted_total`：保留，表示新任务被受理；幂等重放不增加。
- `agent_tasks_by_status{status}`：gauge，按任务状态统计当前数量，状态包含 `running`、`waiting`、`completed`、`cancelled`、`failed`、`expired`。
  - waiting 单独一个 status，不进入 completed；
  - 这是判断“有多少已完成/失败/等待任务”的指标，不要用 execution outcome 反推任务数。

旧指标处理：

- 移除 `agent_tasks_finished_total`，不要保留同名但语义不同的别名；
- 把 `agent_task_duration_seconds` 改为 `agent_task_execution_duration_seconds`（或保留旧名但在文档中明确只统计执行轮次）；
- 把 `agent_tasks_in_flight` 改为 `agent_task_executions_in_flight`；
- 所有旧的指标引用、测试断言和文档示例同步更新。

### 任务状态数量的实现

- 给 `TaskStore` 增加计数能力，例如 `count_by_status(tenant_id, store_id) -> dict[str, int]`。
  - 内存实现：加锁后遍历该 tenant/store 的任务；
  - Postgres 实现：按 `tenant_id`、`store_id` 做 `GROUP BY status`；
  - 返回缺失状态时补 0，不返回 `None`。
- 给 `ExecutionService` 增加按 `Principal` 获取任务状态数量的方法，例如 `task_status_counts(principal)`。
- `/metrics` 请求时：
  - 使用当前 `Principal` 查询该 tenant/store 的任务状态；
  - 调用 metrics 的 `set_task_counts(counts)`，把六个状态都设置（缺失为 0）；
  - 不要把 session_id、task_id 放进标签。
- 计数查询失败时：
  - 记录 warning；
  - 不要让 `/metrics` 返回 500；
  - 不要把旧的计数继续当作当前计数展示：清空状态 gauge 或设置为 NaN，保留其它指标导出；
  - `/readyz` 继续负责数据库可用性。
- 查询是按 scrape 触发的，当前规模可以接受；后续规模扩大再考虑缓存或自定义 collector。

### 指标 API 调整

- `accept_task` 只增加 `agent_tasks_accepted_total`，不再增加 in-flight。
- 增加 `start_execution`、`finish_execution(outcome, seconds)`：
  - 在 `ExecutionService._run` 开始执行前调用 start；
  - 在 finally 中调用 finish，确保异常路径也减 in-flight；
  - 执行结果 waiting 通过 `agent_task_executions_total{outcome="waiting"}` 表达，不进入任务 completed 计数。
- 增加 `set_task_counts` / `clear_task_counts` 方法。
- `/metrics` 仍要求 `X-API-Key`，不改变鉴权。

### 回归测试

- 构造 waiting 任务后：
  - `agent_task_executions_total{outcome="waiting"}` 增加；
  - `agent_tasks_by_status{status="waiting"}` 为 1；
  - `agent_tasks_by_status{status="completed"}` 不包含它；
  - 不存在 `agent_tasks_finished_total`。
- 构造一个阻塞中的 runner：
  - 执行中 `agent_task_executions_in_flight` 为 1；
  - 结束后为 0；
  - 极快完成的任务不能出现负数或错误的先后顺序。
- 任务从 waiting 被 resume 并完成后，任务状态 gauge 的 waiting 减少、completed 增加；执行 outcome 可出现 waiting 和 completed 各一次。
- `TaskStore.count_by_status` 的 tenant/store 隔离和缺失状态补 0。
- `/metrics` 在任务计数查询失败时不返回 500，且不保留过期状态值。
- 旧指标名称的断言同步更新。

## 4. 改动范围

修改：

- `src/agent_app/api/execution.py`：原子取消、幂等 key 锁、执行/in-flight 指标调用、任务状态计数委托
- `src/agent_app/tasks/runner.py`：原子取消 helper，`TaskRunner.cancel` 复用
- `src/agent_app/api/observability.py`：指标拆分/重命名/状态 gauge
- `src/agent_app/api/main.py`：`/metrics` 查询任务状态
- `src/agent_app/tasks/store.py`：`count_by_status`（内存与 Postgres）
- 对应测试：`tests/test_execution_service.py`、`tests/test_api_tasks.py`、`tests/test_heartbeat_and_cursor.py`（或新建专门测试文件）

不要修改：

- 任务表 schema、migration、配置项、依赖清单
- `api/routes.py` 的接口路径/请求字段/鉴权契约
- `TaskStore.accept_chat` / `accept_resume` 的幂等/hash 规则
- 租约、清理器、心跳的既有语义（除指标名称和时序调整）
- CLI 正常路径行为、worker/队列、整体硬超时

## 5. 实施顺序与验收

1. 先修取消竞态，跑取消相关测试和现有测试。
2. 再加幂等 key 锁，跑并发幂等测试。
3. 最后调整指标，更新测试。
4. 全量运行：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration -q
```

验收标准：

- waiting 任务在清理器先过期时，cancel 稳定返回 409，不出现 500。
- 同 key 并发请求稳定返回同一任务，不产生重复任务/重复执行。
- `waiting` 在任务级指标中单独统计，不再计入“已完成任务”。
- in-flight gauge 不会先减后加，也不会为负。
- 旧指标名称的引用清理干净，测试全部通过。
- 当前仍保持单进程；不要因为本方案引入多进程锁或队列。
