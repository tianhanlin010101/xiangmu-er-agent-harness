# 第一阶段修复方案：错误响应头、导入测试隔离、AppError details 序列化

> 给 Cursor 的修复说明。只改 `src/agent_app/api/errors.py` 和 `tests/test_api_skeleton.py` 两个文件。
> 不改 `main.py`、`config.py`、`container.py`、业务代码，不新增依赖。

## 1. HTTPException 响应保留原始 headers

### 问题

[errors.py](src/agent_app/api/errors.py) 的 `handle_http` 重新构造 JSON 响应时，没有继承 `exc.headers`。结果是：

- 405 响应缺少标准的 `Allow` 头；
- 以后 401 的 `WWW-Authenticate`、429 的 `Retry-After` 等头也会丢失。

### 实现要求

- 给 `error_response(...)` 增加可选关键字参数 `headers`（类型为映射 / 可空）。
- 合并规则：
  - 先复制传入的 `headers`；
  - 请求 ID 头必须由当前请求覆盖，不能被传入的 headers 覆盖；大小写不敏感地去掉任何已有的 `x-request-id`；
  - 最后设置 `X-Request-Id` 为当前 `request_id`。
- `handle_http` 调用 `error_response` 时传入 `exc.headers`。
- 响应状态码、错误信封、body 结构保持不变。
- 其它处理器（`AppError`、422、500）不需要传入额外 headers，保持现状。
- 不要修改 `main.py` 的请求 ID 中间件。

### 测试要求

扩展 `test_404_and_405_use_error_envelope`：

- 对 405 断言 `Allow` 头存在且值为 `GET`（TestClient 的 headers 大小写不敏感）。
- 继续断言错误结构、code 和 `X-Request-Id` 一致。

另外增加一个临时路由测试：路由抛出带 headers 的 `HTTPException`（例如 401 + `WWW-Authenticate: Bearer`），断言：

- 状态码正确；
- headers 保留；
- body 仍是统一错误信封；
- 响应头与 body 的 `request_id` 一致。

## 2. 导入安全测试改用独立子进程

### 问题

[test_api_skeleton.py](tests/test_api_skeleton.py) 当前用 monkeypatch + `importlib.reload(main)` 测试导入安全，会留下被污染的模块状态：

- reload 时 `create_app` 的默认参数绑定到了 monkeypatch 的假函数；
- monkeypatch 结束后这两个假默认值仍留在重载后的模块里；
- 当前测试能通过依赖模块导入顺序，后续新增测试或调整顺序可能出现隐性问题。

另外，测试文件顶部已经提前导入 `main`，所以它并没有真正观察“首次导入”是否安全。

### 实现要求

- **删除 `importlib.reload` 的测试写法**，不再在 pytest 进程内重载 `agent_app.api.main`。
- 改用独立子进程做首次导入测试：
  - 使用 `sys.executable` 启动新的 Python 进程；
  - `cwd` 设为项目根目录，保证能找到 `agent_app`；
  - 捕获 stdout / stderr，不要用 `check=True` 直接抛异常，先断言并提供 stderr 作为失败信息；
  - 设置合理 timeout，防止卡死。
- 子进程脚本顺序：
  1. 导入 `agent_app.config`，把 `load_settings` 替换成会抛异常的哨兵；
  2. 导入 `agent_app.container`，把 `build_deps` 替换成会抛异常的哨兵；
  3. 导入 `agent_app.api.main`；
  4. 打印一个成功标记。
- 父测试断言子进程退出码为 0 且输出成功标记。如果失败，断言信息需包含 stderr，方便定位。
- 保留其它测试所需的模块级 `from agent_app.api.main import create_app`；只删除已不再使用的 `importlib` 导入。
- 可以用 `importlib.import_module` 组织子进程脚本，避免大量 import 放在函数赋值后面导致风格问题。

子进程脚本的逻辑示意：

```python
import importlib
import agent_app.config as config

def boom(*args, **kwargs):
    raise AssertionError("import-time side effect")

config.load_settings = boom
container = importlib.import_module("agent_app.container")
container.build_deps = boom
importlib.import_module("agent_app.api.main")
print("import-ok")
```

### 测试要求

- 保留测试名或改为更明确的名称均可，但必须验证的是“全新解释器里的首次导入”。
- 确认测试结束后父进程的 `agent_app.api.main.create_app` 默认参数没有被替换。
- 该测试不能连接真实模型、数据库、MCP，也不依赖本地 `.env` 是否可读（若导入时调用配置加载器，哨兵会立刻报错）。

## 3. AppError.details 统一做 JSON 序列化

### 问题

`AppError.details` 目前原样交给 `JSONResponse`。如果里面包含 `UUID`、`datetime` 等对象，JSON 序列化会失败，原本应该返回的 4xx 会退化成 500。

### 实现要求

- 在 `errors.py` 中统一处理错误响应的 `details`，建议放在 `error_response(..)` 内，这样所有错误处理器都受益。
- 使用 `fastapi.encoders.jsonable_encoder` 转换非 None 的 details。
- 保留原有错误信封结构，字段仍是 `code / message / details / request_id`。
- 如果序列化仍然失败：
  - 记录 warning 日志（可带异常信息）；
  - `details` 降级为 `None`；
  - 仍然返回原本的目标状态码和 `code / message`，**绝对不能让错误处理器自己抛 500**。
- `details` 为 `None` 时保持 `None`，空 dict / 空 list 保持原样。
- 500 的 `internal_error` 仍不带任何异常文本。

### 测试要求

增加或扩展 `AppError` 测试：临时路由抛出：

- `details` 中包含 `UUID` 和 `datetime`；
- 请求后断言返回原状态码（例如 400），不是 500；
- JSON 可以正常解析；
- UUID 被序列化成字符串；
- datetime 被序列化成 ISO 格式字符串；
- `code`、`message`、`request_id` 正常。

保留现有 `AppError` 测试，不要弱化对 status / code / message / details 的断言。

## 4. 只允许修改的文件

- `src/agent_app/api/errors.py`
- `tests/test_api_skeleton.py`

不要修改：

- `src/agent_app/api/main.py`
- `src/agent_app/config.py`、`container.py`、`deps.py`
- `graph/`、`memory/`、`semantic/`、`knowledge/`、`tasks/`、`tools/`
- `pyproject.toml`、`requirements.txt`、`README.md`
- `API最小方案-FastAPI骨架.md`

新增依赖不需要；`subprocess`、`sys`、`pathlib`、`uuid`、`datetime` 都是标准库，`jsonable_encoder` 已随 FastAPI 安装。

## 5. 验收

在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_api_skeleton.py -q
.\.venv\Scripts\python.exe -m pytest -q
```

验收标准：

- 405 响应带有 `Allow` 头，同时保留统一错误结构和 `X-Request-Id`。
- 有自定义 headers 的 HTTP 异常（401 / 429 等）能保留这些 headers。
- “导入安全”测试使用独立子进程，不再使用 `importlib.reload`，且不会污染父进程模块状态。
- `AppError.details` 包含 `UUID` / `datetime` 时能正常返回 4xx，且不返回内部异常文本。
- 原有全部测试通过，其它 API 行为不变。
