# 第一阶段：FastAPI 最小服务骨架（交给 Cursor）

> 目标：在现有同步智能体外面加一层最小 HTTP 外壳。只做启动、探活、错误处理，不做业务接口。
> 现有图、记忆、语义、知识库、任务逻辑一律不动。

## 1. 本次做什么

- 新增 `agent_app.api` 包。
- 用 `lifespan` 在服务启动时构建一次 `Deps`、`react` 图、`TaskRunner`，放进 `app.state`；关闭时释放 MCP 和 checkpointer。
- 提供 `GET /healthz`。
- 统一错误响应格式。
- 每个请求带 `X-Request-Id`。
- 补充最小测试和依赖声明。

**本次不做：**

- 不做 `/v1/chat`、`/v1/tasks/{id}/resume` 等业务接口。
- 不做鉴权、CORS、限流、流式输出。
- 不做 `/readyz`、会话锁、幂等键、队列、worker。
- 不修改 `graph/`、`memory/`、`semantic/`、`knowledge/`、`tasks/`、`tools/`、`skills`、`mcp`。
- 不修改 CLI（`__main__.py`）行为。
- 不修改 `config.py`、`container.py`、`deps.py`，本次不增加新配置项。
- `.env.example` 不改。

## 2. 文件清单

新增：

```text
src/agent_app/api/__init__.py       # 空文件或只放包的 docstring
src/agent_app/api/main.py           # create_app、lifespan、模块级 app、请求 ID 中间件
src/agent_app/api/errors.py         # AppError、错误响应、异常处理器注册
tests/test_api_skeleton.py          # 本次新增测试
```

修改：

- `pyproject.toml`：在 `project.dependencies` 增加 `fastapi`、`uvicorn`。
- `requirements.txt`：增加 `fastapi`、`uvicorn`。
- `README.md`：增加一小节 HTTP 启动方式和 `/healthz` 说明。
- 如仓库要求更新 lock 文件，按现有方式重新生成，不要手改版本号。
- 不违反现有依赖风格，不引入 ORM、日志库等无关依赖。

暂不创建：`routes.py`、`schemas.py`、`security.py` 等空壳文件，等业务接口出现再建。

## 3. 应用工厂与 lifespan

`src/agent_app/api/main.py` 提供：

```python
def create_app(
    *,
    settings_loader=load_settings,
    deps_factory=build_deps,
) -> FastAPI:
    ...
```

- `settings_loader` 默认 `agent_app.config.load_settings`。
- `deps_factory` 默认 `agent_app.container.build_deps`。
- 测试时同时注入两者，避免依赖本地 `.env` 和真实外部服务。
- 模块末尾保留 `app = create_app()` 供 uvicorn 使用。
- **导入模块和调用 `create_app()` 时，不能读取 `.env`、不能调用 `load_settings()` / `build_deps()`、不能连数据库或启动 MCP。** 这些动作只能在 lifespan 启动阶段发生。

lifespan 逻辑参考：

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = settings_loader()
    deps = deps_factory(settings)
    try:
        import agent_app.graph.builder  # 触发 "react" 注册
        graph = AgentFactory.create("react", deps)
        app.state.deps = deps
        app.state.runner = TaskRunner(graph, deps)
        yield
    finally:
        if deps.mcp_host is not None:
            deps.mcp_host.close()
        if deps.checkpointer is not None:
            deps.checkpointer.close()
```

要求：

- `Deps`、编译后的图、`TaskRunner` 各只创建一次，整个进程共享。
- 即使构图失败，已经创建的 MCP / checkpointer 也要在 `finally` 中释放。
- 启动时配置非法或依赖构建失败，让服务直接启动失败，**不要吞异常假装健康**。此时 `/healthz` 不可访问，属于预期的 fail-fast。
- `/healthz` 路由本身不访问任何依赖；服务启动成功后，它不代表数据库或 MCP 一定可用。
- 路由全部使用普通 `def`（同步），不要写 `async def` 去调用同步的 `TaskRunner`、模型或 SQL；本阶段只有 lifespan 是 async。
- 不在这里启动额外线程或后台任务。
- 不重写全局 logging 配置；用 `logging.getLogger("agent_app.api")`。

## 4. `GET /healthz`

- HTTP 200。
- 响应体：

```json
{"status": "ok"}
```

- 不查数据库、模型、MCP、checkpointer。
- 不需要鉴权。
- `/healthz` 不使用业务统一信封；错误响应才使用下面的统一结构。
- 正常响应也带 `X-Request-Id` 响应头。

## 5. 请求 ID

- 每个请求生成一个 `uuid4().hex`，存入 `request.state.request_id`。
- 正常响应由中间件加 `X-Request-Id` 响应头。
- 错误响应体里的 `request_id` 和响应头一致。
- 异常处理器里拿不到 `request.state.request_id` 时自行生成一个兜底。
- 500 响应可能不经过普通中间件，所以异常处理器创建响应时必须显式带 `X-Request-Id`。

## 6. 统一错误处理

错误响应统一为：

```json
{
  "error": {
    "code": "not_found",
    "message": "资源不存在",
    "details": null,
    "request_id": "a1b2c3..."
  }
}
```

`Content-Type` 为 `application/json`。

在 `errors.py` 中定义：

```python
class AppError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400, details=None):
        ...
```

异常处理映射：

| 异常 | HTTP 状态 | code | message | details |
|---|---|---|---|---|
| `AppError` | 异常自带，默认 400 | 异常自带 | 异常自带 | 异常自带，默认 null |
| `RequestValidationError` | 422 | `validation_error` | `请求参数不合法` | 字段 `loc` / `msg` / `type` 列表，不回显 `input` |
| `StarletteHTTPException` | 原状态码 | 404 `not_found`；405 `method_not_allowed`；其它 `http_error` | 原 detail 或通用提示 | null |
| 未捕获 `Exception` | 500 | `internal_error` | `服务器内部错误` | null |

要求：

- 500 时用 `logger.exception` 记录异常和 `request_id`，响应体不能出现异常文本、堆栈、SQL、密钥。
- 参数校验的 `details` 不要返回原始输入值。
- 404、405 必须返回统一错误结构，不能是 FastAPI 默认的 `{"detail": ...}`。
- 不捕获 `BaseException`，不吞 `KeyboardInterrupt` / `SystemExit`。
- `create_app()` 中集中注册异常处理器和请求 ID 中间件；`errors.py` 对外提供类似 `register_error_handlers(app)` 的函数，避免 `main.py` 过长。

## 7. 测试

新增 `tests/test_api_skeleton.py`。测试全部使用假依赖，绝不连接真实模型、Postgres、Weaviate、MCP，也不依赖本地 `.env`。创建 app 时同时注入假的 `settings_loader` 和 `deps_factory`。

假依赖对象至少包含：

- `checkpointer`：`None` 或带 `saver=None` 和 `close()` 的假对象。
- `mcp_host`：`None` 或带 `close()` 的假对象。
- `task_store`：`None`。**必须提供**，因为 `TaskRunner.__init__` 会读取 `deps.task_store`。
- `settings`：占位对象即可。

至少覆盖：

1. **导入安全**：导入 `agent_app.api.main` 不读取 `.env`，不调用 `load_settings` / `build_deps`。
2. **lifespan**：`TestClient` 进入时假 `deps_factory` 调用一次，`app.state.runner` 存在；退出后假 `mcp_host.close()`、假 `checkpointer.close()` 各调用一次。
3. **健康检查**：`GET /healthz` 返回 200、`{"status": "ok"}`，带 `X-Request-Id`。
4. **404 / 405**：未知路径和错误方法返回统一错误结构，响应头与 body 的 `request_id` 一致。
5. **422**：临时测试路由带 `q: int` 查询参数，非法值返回统一错误结构，不回显原始输入。
6. **500**：临时测试路由抛出 `RuntimeError("secret detail")`；用 `TestClient(app, raise_server_exceptions=False)`，断言 500、`internal_error`、body 不含 `secret detail`、带 `X-Request-Id`。
7. **AppError**：临时测试路由抛出自定义错误，验证状态码、code、message、details 按预期返回。

每个用例独立创建 app，避免临时路由互相影响。

## 8. 验收

在项目根目录：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_api_skeleton.py -q
.\.venv\Scripts\python.exe -m pytest -q
```

启动服务（需要当前 `.env` 有合法配置，lifespan 会构建真实依赖）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn agent_app.api.main:app --host 127.0.0.1 --port 8000
```

另开终端验证：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/healthz
```

验收标准：

- 原有测试全部通过，新增测试全部通过。
- 没有 `.env` 时 `import agent_app.api.main` 仍能成功；真正启动服务时才要求配置合法。
- `/healthz` 返回 200，且不查询任何外部服务。
- 404、405、422、500、`AppError` 都返回同一种错误结构，500 不泄漏异常信息。
- 现有 CLI（`python -m agent_app`）行为不变。

## 9. 实现约束

- 风格沿用项目现有约定：中文 docstring、`from __future__ import annotations`、清晰的类型标注。
- 最小实现，不做“以后可能用到”的鉴权、业务路由、模型或服务抽象。
- 本次结束时只留下 `app.state.deps` 和 `app.state.runner` 供下一步使用。
- 先保证测试通过和边界清晰，再交付；不要为了适配测试去修改现有业务代码。
