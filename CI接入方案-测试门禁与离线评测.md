# CI 接入方案：测试门禁、离线评测与版本固化

> 给 Cursor 的实施说明。目标是在 GitHub Actions 上固化质量门禁，所有 PR 都验证：
>
> - 单元测试
> - 真实 Postgres 集成测试
> - 真实 API 进程 + 假 LLM 的 E2E 故障演练
> - 语义路由 / 知识库检索 / 工具选择的离线回归基线
> - ruff lint + mypy 类型检查
>
> CI 不调用真实 LLM、真实 embedding、Weaviate 或外部 MCP。价格、网络和模型随机性都不应该让 PR 变红。

## 0. 先提交并确定 tag 时机

### 0.1 立即提交当前基线

当前工作区已有未提交的 E2E/连接池改动。先把它们作为独立基线提交，不要和 CI 改动混在一起：

- `tests/e2e/`、`tests/conftest.py`
- `deploy/uvicorn-logging.json`
- `src/agent_app/checkpoint/runtime.py`
- 各 Postgres 连接池的健康检查
- `src/agent_app/api/execution.py` 的 replay 日志
- 相关测试、README
- 是否提交方案文档由项目习惯决定，建议放到 `docs/`，不要提交 `.env`、`.venv`、缓存和临时文件

建议 commit：

```text
test: 固化真实进程故障演练与数据库连接恢复

- 补 E2E：waiting 跨重启、running 强杀、幂等重放、PG 断连、429
- checkpointer 改为连接池，所有 PG 池增加连接健康检查
- 补齐任务日志与 replay request_id
```

### 0.2 版本与 tag 的顺序

当前 `pyproject.toml` 版本是 `0.1.0`。建议：

1. **现在先提交当前基线**，保证工作区不丢东西；
2. 在新提交里加入 CI、离线评测、lint/type 和版本号 `0.2.0`；
3. 推送分支、开 PR，等 CI 全部通过并合并到 `main`；
4. **在通过 CI 的 main 提交上打正式 tag `v0.2.0`**；
5. 推送 tag，确认 tag 触发的 CI 也通过。

理由：如果把 `v0.2.0` 打在没有 CI 配置的提交上，tag 本身并不等于“经过 CI 验证的版本”。正式 tag 应与 `pyproject.toml` 的版本一致。如果当前必须先留一个快照，使用 `v0.2.0-rc.1`，正式 `v0.2.0` 留到 CI 绿之后。

```powershell
# 提交当前已验证的 E2E 基线
git add tests/e2e tests/conftest.py deploy src tests README.md pyproject.toml
git commit -m "test: 固化真实进程故障演练与数据库连接恢复"

# 完成 CI 方案并提交后
git push -u origin cursor/fastapi-task-api-reliability
# 开 PR 到 main；等 quality / integration / e2e / evals 全绿
# 合并后，在 main 上：
git tag -a v0.2.0 -m "v0.2.0: API reliability, E2E drills and CI gates"
git push origin v0.2.0
```

注意：当前 remote 是 GitHub 仓库；如果 Cursor 运行环境没有 GitHub 推送凭据，先完成本地提交，再由本机已登录的终端执行 push / PR。不要把 token 写进文件或命令历史中的仓库配置。

## 1. 依赖、lint 和类型检查

### 1.1 依赖安装

继续使用 README 的 pip 方式，但增加开发依赖文件：

```text
requirements-dev.txt
  -r requirements.txt
  pytest==<固定版本>
  ruff==<固定版本>
  mypy==<固定版本>
  # mypy 需要时再增加 types-PyYAML 等精确 stubs
```

- 在 `pyproject.toml` 的 `[project.optional-dependencies].dev` 同步加入 ruff、mypy，方便本地 `pip install -e ".[dev]"`。
- 实现时固定 ruff/mypy 的具体版本，不要在 CI 里安装浮动的 latest。
- CI 安装：

```text
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
python -m pip install -e . --no-deps
python -m pip check
```

**不要直接使用当前的 `requirements.lock.txt`**：它是 UTF-16，包含一个指向旧提交的 `-e git+...@2cfaa1b` 自身引用，并含 `pywin32`。Linux runner 上会装错版本或失败。本次先用 `requirements.txt`/`requirements-dev.txt`；后续单独生成跨平台 UTF-8 依赖锁，不要把这个修复混进 CI 首次接入。

### 1.2 Ruff

加入最小但有效的 lint 门禁，不追求首日全规则：

```toml
[tool.ruff]
target-version = "py311"
line-length = 100

[tool.ruff.lint]
select = ["E4", "E7", "E9", "F", "I"]

[tool.ruff.lint.per-file-ignores]
"scripts/*.py" = ["E402"]   # scripts 需要在 import 前插入 src
```

- 在本地先运行 `ruff check .`，修复现有问题。
- 不要用 `# noqa` 大量压掉真实问题；只有明确的兼容层/动态边界才用局部 ignore。
- `ruff format --check` 暂不作为本次门禁，避免首次接入同时产生全仓格式化 diff；可以在后续单独的 style-only 提交里打开。
- 脚本按 `scripts/*.py` 做 E402 ignore，避免破坏现有的 `sys.path.insert` 启动方式。

### 1.3 mypy

```toml
[tool.mypy]
python_version = "3.11"
ignore_missing_imports = true
mypy_path = "src"
```

CI 运行：

```text
mypy src/agent_app
```

- 首期检查 `src/agent_app`，不检查 `scripts/` 和 tests；后续可再扩大范围。
- 不启用全量 strict；先保证现有代码在 `ignore_missing_imports` 下全绿。
- 类型错误应修复，不要在 CI 中使用 `--ignore-errors` 或仅检查少量文件。

## 2. GitHub Actions 工作流

新增 `.github/workflows/ci.yml`。触发：

```yaml
on:
  push:
    branches: [main]
    tags: ["v*"]
  pull_request:
    branches: [main]
  workflow_dispatch:
```

- 推 feature branch 不直接触发；通过 PR 触发。合并 main 和创建 tag 会再次跑。
- 使用 `permissions: contents: read`。
- 配置 `concurrency` 取消同一 ref 上的旧运行。
- 每个 job 设置 `timeout-minutes`（建议 15–20）。
- 使用 Python 3.11 和 pip cache。
- 不使用 GitHub Secrets；CI 不需要真实的 LLM/外部服务凭据。

全局环境放不可变的安全值：

```yaml
env:
  PYTHON_VERSION: "3.11"
  LLM_API_KEY: ci-dummy-key
  LLM_BASE_URL: http://127.0.0.1:9/v1
  LLM_MAX_RETRIES: "0"
  MCP_CONFIG: ""
  EMBEDDING_ENABLED: "false"
  PYTHONUTF8: "1"
```

`LLM_BASE_URL` 故意指向本机不可达端口：如果任何代码意外构造真实模型客户端，会快速失败，而不会偷偷产生费用。E2E 的 API 子进程由 harness 覆盖为本地 stub；工具评测用 replay 模型，不会创建 `ChatOpenAI`。

### 2.1 `quality`：lint + 类型检查 + 单元测试

无 Postgres 服务。步骤：

1. checkout + setup-python（3.11，pip cache）
2. install（见 1.1）
3. `python -m pip check`
4. `ruff check .`
5. `mypy src/agent_app`
6. `pytest -q`

依赖 `tests/conftest.py` 的默认 marker 选择：不跑 integration/e2e。该 job 不需要 Postgres、真实 LLM 或 `.env`。

### 2.2 `integration`：真实 Postgres 集成测试

服务：

```yaml
services:
  postgres:
    image: postgres:16
    env:
      POSTGRES_USER: agent
      POSTGRES_PASSWORD: agent
      POSTGRES_DB: agent_test
    ports:
      - "5432:5432"
    options: >-
      --health-cmd "pg_isready -U agent -d agent_test"
      --health-interval 5s
      --health-timeout 5s
      --health-retries 10
```

job env：

```text
POSTGRES_DSN=postgresql://agent:agent@127.0.0.1:5432/agent_test
CHECKPOINT_DSN=postgresql://agent:agent@127.0.0.1:5432/agent_test
```

执行：

```text
pytest -m integration -q
```

说明：

- 不启动 Weaviate。依赖 Weaviate 的集成测试会 skip；单元测试里已有 Fake/FakeEmbedder 对混合融合逻辑的覆盖。向量/混合检索的真实 Weaviate 集成留作后续可选 job。
- 不设置 `KB_IDS`；需要 KB_IDS 的集成测试会跳过。E2E/eval 的 KB 在各自 job 内准备，互不复用。
- 测试用 Postgres 是临时服务，不连接开发库。

### 2.3 `e2e`：真实 API 进程故障演练

服务数据库名用 `agent_e2e`：

```yaml
services:
  postgres:
    image: postgres:16
    env:
      POSTGRES_USER: agent
      POSTGRES_PASSWORD: agent
      POSTGRES_DB: agent_e2e
    ports:
      - "5432:5432"
    options: >-
      --health-cmd "pg_isready -U agent -d agent_e2e"
      --health-interval 5s
      --health-timeout 5s
      --health-retries 10
```

job env：

```text
E2E_POSTGRES_DSN=postgresql://agent:agent@127.0.0.1:5432/agent_e2e
```

执行：

```text
pytest -m e2e -q
```

现有 [tests/e2e/test_failure_drill.py](tests/e2e/test_failure_drill.py) 已覆盖 5 个场景；不需要在 CI 中再启动单独 API 进程。测试 harness 会启动真实 `uvicorn`、使用假 LLM、`APP_ENV=prod`，并强制断开测试库连接。E2E 必须串行，workflow 默认串行即可，不要加 xdist。

### 2.4 `evals`：离线回归基线

服务数据库名 `agent_eval`；job 与 2.2 类似，但 env 至少包含：

```text
POSTGRES_DSN=postgresql://agent:agent@127.0.0.1:5432/agent_eval
CHECKPOINT_DSN=postgresql://agent:agent@127.0.0.1:5432/agent_eval
SEMANTIC_ENABLED=true
LLM_API_KEY=ci-dummy-key
LLM_BASE_URL=http://127.0.0.1:9/v1
LLM_MAX_RETRIES=0
MCP_CONFIG=
EMBEDDING_ENABLED=false
```

步骤：

```bash
python scripts/seed_semantic_demo.py
KB_ID=$(python scripts/seed_eval_kb.py)
echo "KB_IDS=$KB_ID" >> "$GITHUB_ENV"
python scripts/eval_semantic_routing.py
python scripts/eval_retrieval.py --mode fts --kb-id "$KB_ID" --baseline evals/retrieval_baseline.json
python scripts/eval_tool_selection.py --model-mode replay --cases evals/tool_selection_ci.json --cassette evals/cassettes/tool_selection.json
```

- CI 只跑 `mode=fts`：不连 Weaviate、不调用 embedding。
- `eval_retrieval.py` 的基线检查和 `eval_tool_selection.py` 的 replay 适配见第 3 节。
- 安装步骤只安装 runtime + pytest，工具评测不构建真实模型。
- 如果 PR 中 MCP 配置或向量功能变化，相关单元测试会跑；真实 MCP/Weaviate 回归不在这个 job。

### 2.5 分支保护

第一次 CI 全绿后，在 GitHub 设置里把 `quality`、`integration`、`e2e`、`evals` 设为 main 的 required checks。之后所有 PR 必须全绿才能合并。正式 tag 只在合并后的受保护 main 上创建。

## 3. 离线评测方案

### 3.1 语义路由：补一个独立基线

目前项目没有独立的语义路由评测脚本；`eval_tool_selection.py` 的 route 断言只覆盖 metric/general/none，缺少 ambiguous、未认证指标、不支持时段和历史时段继承。补：

- `evals/semantic_routing.json`
- `scripts/eval_semantic_routing.py`

脚本不需要 LLM，也不依赖 Postgres：

- 使用 `Settings` 构造无 DB 的 deps（`llm_api_key="ci-dummy"`，`postgres_dsn=""`，`mcp_config=""`，`semantic_enabled=true`）。
- 使用真实 `SemanticLayer` 和 `semantic_gate`，模型只传一个不会被调用的占位对象。
- cases 至少覆盖：
  - `上月收入多少` → ambiguous，四个收入候选
  - `营收` → ambiguous，签收/确认两个候选
  - `签收收入` → metric / `revenue.signed`，period 默认 last_month、assumed=true
  - `revenue.signed` → metric，exact id
  - `利润是多少` → none，含“没有找到认证指标”
  - `去年收入` → none，含“暂不支持”，无候选
  - `你好` → general
  - `12*(3+4) 等于多少` → general
  - 历史时段继承：先记一轮 `本月收入多少`，再问 `签收收入` → metric / this_month / assumed=false
- 每个 case 断言:route、metric_id、候选集合、period、assumed、必要的 reason 子串。
- 全部通过退出 0；任何一条不符合退出 1，并打印期望/实际。不要靠人工看输出。

### 3.2 知识库检索：真实 Postgres FTS 基线

现有 [scripts/eval_retrieval.py](scripts/eval_retrieval.py) 需要真实 KB、Weaviate/embedding 环境才能完整运行。CI 改成可重复的 FTS 基线：

1. 新增 `scripts/seed_eval_kb.py`：
   - 用 `build_ingestor(settings)` 创建/取得一个 KB（如 `name="ci-eval"`）。
   - 上传 [knowledge/refund-policy.md](knowledge/refund-policy.md)（`tests/test_kb_retrieval.py` 使用的 fixture）。
   - 回填 FTS。
   - **stdout 只输出 KB UUID**，方便 CI 捕获为 `KB_IDS`。
   - 不调用 embedding、不连接 Weaviate。
2. 增强 [scripts/eval_retrieval.py](scripts/eval_retrieval.py)：
   - 增加 `--baseline evals/retrieval_baseline.json` 和 JSON 报告输出。
   - 除 recall@k/MRR 外，统计负例（`answerable=false`）的误命中数/误命中率。
   - 与 baseline 比较，任何一个指标低于基线、或误命中高于基线就返回非 0。
   - CI 用 `--mode fts --kb-id <seed-id>`。
3. 新增 `evals/retrieval_baseline.json`：
   - 先在本地用 fixture 跑一次，记录实际 recall@k、MRR、neg_hits；不要拍脑袋写 1.0。
   - 把这些值作为首版基线提交；未来只能持平或更好。
   - 如果当前 FTS 召回明显过低，先修检索/切块，不要用降低基线掩盖。
4. 说明：
   - 该基线和 `kb-search` 工具用例使用同一 fixture KB。
   - CI 不覆盖 Weaviate 向量/混合路径；相关逻辑由单元测试的 Fake 组件覆盖。
   - 若以后要把 Weaviate 也纳入 CI，另加带 Weaviate service 的 job，并用 `FakeEmbedder`，不要引入真实 embedding API。

### 3.3 工具选择：假模型 replay

现有 `eval_tool_selection.py` 调用真实模型，CI 必须改成离线回放：

1. 新增 `evals/tool_selection_ci.json`：
   - 从 [evals/tool_selection.json](evals/tool_selection.json) 取出不依赖外部 MCP 的 9 个用例。
   - 排除 `deepwiki-structure`、`bailian-web-search`（需要外部 MCP）。
   - 保留 calculator、now、kb_search、三个 skill、两个 metric route、no-tool hello。
   - 每个用例仍保留 expected route / must_calls / forbid_tools / no-tool 断言。
2. 修改 [scripts/eval_tool_selection.py](scripts/eval_tool_selection.py)：
   - `--model-mode live|replay`，新增 `--cassette` 参数。
   - replay 时使用自定义 `ReplayChatModel`，通过 `build_deps(settings, model=replay_model)` 注入；不创建 `ChatOpenAI`。
   - `ReplayChatModel` 支持 `bind_tools`、`invoke`，按 case id 返回预先记录的 `AIMessage` 序列；缺 case 或响应耗尽直接失败。
   - 支持记录模式（单独的 `--record` 或 `scripts/record_tool_selection.py`），本地接真实模型时把模型响应写入 cassette；CI 永远不启用记录模式。
   - 保持现有跳过逻辑：CI case 集合必须没有 skip、没有 fail，否则返回非 0。
3. 新增 `evals/cassettes/tool_selection.json`：
   - 用 `evals/tool_selection_ci.json` 在本地真实模型上录制一次。
   - 录制前按 2.4 相同方式准备 semantic 和 KB fixture，设置 `KB_IDS`；使用真实 `LLM_API_KEY`/`LLM_BASE_URL`。
   - cassette 只保存模型响应（最终文本、tool_calls、tool id、参数），不保存密钥、不保存请求头。
   - 录制是本地一次性操作，**不属于 CI**；录制完提交 cassette。
   - 录制命令示例（本地）：

```powershell
# 先准备 semantic / KB fixture，并设置 KB_IDS
.\.venv\Scripts\python.exe scripts\eval_tool_selection.py --record `
  --cases evals\tool_selection_ci.json `
  --cassette evals\cassettes\tool_selection.json
```

4. 局限：
   - replay 是冻结的模型输出，不衡量模型能力变化；如果修改 prompt、工具定义或技能，需要重新录制并审查 diff。
   - MCP 两个用例不在 PR CI 中；MCP 连接/工具调用由单元测试覆盖，真实外部 MCP 评估不放进 CI。
   - 若需要生产模型质量回归，另做定时/手动 live eval，不要把真实 LLM 放进 PR 必需检查。

## 4. 本地复现与验收

```powershell
# 安装开发依赖
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip install -e . --no-deps

# lint / 类型 / 单测
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy src/agent_app
.\.venv\Scripts\python.exe -m pytest -q

# Postgres 集成测试（本地需 .env 或环境变量）
.\.venv\Scripts\python.exe -m pytest -m integration -q

# E2E 故障演练（专用库）
$env:E2E_POSTGRES_DSN = "postgresql://agent:<password>@127.0.0.1:5432/agent_e2e"
.\.venv\Scripts\python.exe -m pytest -m e2e -q

# 离线评测（专用库；按 2.4 准备种子和 KB_IDS）
$env:POSTGRES_DSN = "postgresql://agent:<password>@127.0.0.1:5432/agent_eval"
$env:EMBEDDING_ENABLED = "false"
.\.venv\Scripts\python.exe scripts\seed_semantic_demo.py
$kb = (.\.venv\Scripts\python.exe scripts\seed_eval_kb.py).Trim()
$env:KB_IDS = $kb
.\.venv\Scripts\python.exe scripts\eval_semantic_routing.py
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode fts --kb-id $kb --baseline evals\retrieval_baseline.json
.\.venv\Scripts\python.exe scripts\eval_tool_selection.py --model-mode replay --cases evals\tool_selection_ci.json --cassette evals\cassettes\tool_selection.json
```

验收标准：

- PR 上四类检查全部通过：`quality`、`integration`、`e2e`、`evals`。
- CI 中没有真实 LLM/embedding 调用，没有真实 API key，没有外部 MCP/Weaviate。
- 语义路由基线、检索基线、工具选择基线都能在 CI 中拦住回归。
- main 通过 CI 后创建 `v0.2.0`，tag 触发的 CI 也通过。
- `pyproject.toml` 版本为 `0.2.0`。

## 5. 预计文件清单

新增：

- `.github/workflows/ci.yml`
- `requirements-dev.txt`
- `scripts/eval_semantic_routing.py`
- `scripts/seed_eval_kb.py`
- `evals/semantic_routing.json`
- `evals/tool_selection_ci.json`
- `evals/retrieval_baseline.json`
- `evals/cassettes/tool_selection.json`

修改：

- `scripts/eval_retrieval.py`：baseline、JSON 报告、负例误命中
- `scripts/eval_tool_selection.py`：live/replay/record 模式、注入模型
- `pyproject.toml`：ruff/mypy 配置、dev 工具、版本号 `0.2.0`
- `README.md`：CI、离线评测、工具选择 cassette 重录流程
- 按需补 `types-PyYAML` 等 mypy stubs

## 6. 本方案不做

- 不把真实 DeepSeek、embedding API、Weaviate 或外部 MCP 放进 PR CI；
- 不做真实模型的在线质量评测；
- 不改 `requirements.lock.txt` 的既有格式/旧自引用（只记录为后续依赖治理任务）；
- 不启用 `ruff format --check`、覆盖率门槛、部署发布流水线；
- 不改变任务执行架构、数据库 schema、API 契约。

## 7. 需要明确的三个限制

1. **工具选择 CI 是录制回放**，能发现图/工具/技能/契约回归，不能发现模型自身选错工具的质量变化。
2. **检索 CI 是 FTS 基线**，不覆盖 Weaviate 向量/混合路径；向量路径目前靠单元测试和本地 Weaviate 集成测试。
3. **MCP 两个工具选择用例不在 PR CI**；MCP 单元测试仍跑；外部服务评估需要单独环境。
