# API 可靠性修复方案：心跳竞态、心跳异常、游标校验

> 给 Cursor 的修复说明。只处理三个已确认的问题，不扩大范围。
> 不改任务状态机语义、数据库 schema、API 契约或并发模型，不新增依赖。

## 1. 心跳停止与会话锁释放竞态

### 现状问题

[execution.py](src/agent_app/api/execution.py) 的 `_run` 在 `finally` 中当前顺序是：

1. `_release(ctx)` 释放 session 锁；
2. `_stop_heartbeat(task_id)` 停止心跳。

任务刚进入 `waiting` 时，旧 worker 释放 session 锁后，客户端可能立即 `/resume`，新 worker 注册了同一个 `task_id` 的新心跳；旧 worker 随后按 `task_id` 调用 `_stop_heartbeat`，把新心跳弹出并停掉。新执行就失去续租。

### 实现要求

同时做两件事，不要只依赖其中一个：

1. **心跳按“每次执行实例”管理，而不是只用 `task_id` 管理**
   - 每次 `_run` 调用 `_start_heartbeat` 时获得一个独立的运行 token（或一个带 token 的 handle）；
   - `_heartbeats` 以 token 为 key，而不是以 `task_id` 为 key；
   - `_stop_heartbeat` 只停止传入的这一次执行对应的心跳，不能按 `task_id` 查找并停止所有同名心跳；
   - `_stop_all_heartbeats` 在关闭时按 handle 遍历停止所有心跳；
   - 旧 worker 的清理操作绝不能影响之后同一个 `task_id` 的新执行心跳。

2. **调整正常结束时的清理顺序**
   - `_run` 的 `finally` 必须先停止本次执行的心跳，再释放 session 锁，最后释放执行名额；
   - 当前 `_release` 同时做 session 锁和额度释放，需要保证心跳停止发生在 session 锁释放之前；
   - 关闭服务时仍然保持“先等 task future（期间心跳继续续租）→ 再停所有心跳和清理器 → 再关线程池”的现有顺序。

可以保留 `_stop_heartbeat` 的幂等性：同一 handle 重复停止不应报错。

### 回归测试

必须新增一个确定性的“waiting 后立即 resume”测试，不要只依赖 `sleep` 碰运气。建议：

- 用测试子类或可注入钩子，让旧 worker 在释放 session 锁之后短暂停顿（例如在 `_release` 中放一个 `Event` 屏障）；
- 等旧 worker 停在这个点后，立即调用 `resume`；
- 等新执行的心跳建立后放行旧 worker；
- 断言旧 worker 清理结束后，新执行的心跳仍然存活，并且后续 `renew_lease` 仍会发生、租约继续延长；
- 用旧的按 `task_id` 管理心跳的实现跑这个测试时，测试应失败。

另外建议加一个更小的单元测试：同一 `task_id` 的两次执行拥有不同心跳 handle，停止旧 handle 不影响新 handle。

## 2. 心跳线程遇到存储异常直接退出

### 现状问题

[execution.py](src/agent_app/api/execution.py) 的心跳循环调用 `renew_lease` 时没有捕获异常。Postgres 连接瞬断、连接池超时、`OperationalError` 等都会让心跳线程退出；恢复后不会再续租，任务可能被清理器误判为过期。

### 实现要求

- 心跳循环中捕获 `renew_lease` 抛出的普通 `Exception`：
  - 记录 `event=task_heartbeat_error`、`task_id`、`error_type`（异常类名）；
  - 不要打印异常消息中的连接串、SQL 或数据；
  - 记录后继续循环，等待下一个心跳周期重试；
  - 不要因为一次异常就退出线程，也不要形成无间隔的忙循环。
- `renew_lease` 返回 `False` 表示明确的 owner/status 不匹配，可以记录一次 `event=task_heartbeat_miss` 后退出线程；这和异常不同。
- 心跳线程必须能被正常停止（`Event`）；`close` 仍能停止所有心跳。
- 补上心跳失败的可观测性：
  - 在 `observability.py` 增加心跳失败指标：建议 `agent_task_heartbeat_errors_total{error_type}`（异常）和 `agent_task_heartbeat_miss_total`（owner/status 不匹配）两个 Counter；
  - `ExecutionService` 通过已有的可选 `metrics` 对象上报；
  - 指标标签只用异常类名，不把 task_id、session_id、SQL、异常消息放进标签。
- 不改变清理器对 lease 过期的判断规则，不自动重试任务。

### 回归测试

用会间歇性抛异常的假 store：

- 第一次或前几次 `renew_lease` 抛异常，之后返回 True；
- 用一个会阻塞的任务 runner 让任务保持 `running`；
- 用较短的心跳/租约配置和 `Event` 等待，确认：
  - 异常发生后心跳线程仍然存活；
  - 后续 `renew_lease` 仍被调用并成功续租；
  - 失败计数/日志包含异常类型；
  - 任务最终可以正常完成，不会被误标为 failed。

再加一个测试：`renew_lease` 持续返回 False 时，心跳线程退出，但任务执行本身不受影响。

## 3. 非法 cursor 导致 500

### 现状问题

[schemas.py](src/agent_app/api/schemas.py) 的 `decode_cursor` 只捕获了部分异常。像 `cursor=W10`（base64 解码为 JSON `[]`）会触发 `TypeError`，接口返回 500 而不是 422。

### 实现要求

- `decode_cursor` 返回 `None` 的所有非法输入至少包括：
  - 非 base64、非 UTF-8、非 JSON；
  - JSON 是 `[]`、字符串、`null`、数字等非对象；
  - 缺少 `t` 或 `id`；
  - `t` / `id` 不是字符串；
  - `t` 不是合法 ISO 时间；
  - `id` 为空字符串。
- 解析后先判断 `isinstance(data, dict)`，再取字段；校验 `t` / `id` 类型；保留现有时间戳解析。
- 捕获 `TypeError`，以及 base64/JSON/时间解析可能抛出的异常；不要把异常抛到路由层。
- 不要改变正常 cursor 的编码格式，也不要改变路由的状态码约定：非法 cursor 仍然是 422 `validation_error`。

### 回归测试

- 直接测试 `decode_cursor`：对 `[]`、`"text"`、`null`、缺字段字典、字段类型错误分别返回 `None`；
- 新增 API 测试：`GET /v1/tasks?session_id=...&cursor=W10` 返回 422，错误码为 `validation_error`，不能是 500；
- 保留现有 `%%%` 非法 base64 的 422 测试。

## 4. 改动范围

修改：

- `src/agent_app/api/execution.py`
- `src/agent_app/api/observability.py`
- `src/agent_app/api/schemas.py`
- 对应测试：`tests/test_execution_service.py`、`tests/test_api_tasks.py`（或新增一个专门的测试文件）

不要修改：

- `tasks/store.py`、`tasks/runner.py` 的状态转换和租约语义；
- `api/routes.py` 的新增接口契约；
- 数据库 migration、配置项、依赖；
- CLI 行为；
- 任务自动重试、整体硬超时、worker 化等未完成范围。

## 5. 验收

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration -q
```

验收标准：

- 新增的确定性竞态测试通过，旧 worker 的清理不再影响新执行心跳；
- 心跳遇到短暂存储异常不退出，恢复后继续续租；错误数量/原因可查；
- `cursor=W10` 等“合法 base64、非法结构”输入返回 422；
- 原有 296 个单元测试和 39 个集成测试继续全部通过；
- API 对外契约、CLI 和任务状态机语义不变。
