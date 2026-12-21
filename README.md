# 最小可执行智能体

一条链路：命令行提问，单智能体在模型和工具之间循环，然后给出回答。

计算走 `calculator`，当前时间走 `now`。普通问答会在系统提示里挂技能目录；需要时模型调用 `skill(name)` 读取 `skills/*/SKILL.md` 正文。

## 安装

需要 Python 3.11 或更高版本。在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .env.example .env
```

开发依赖（lint / 类型检查 / 固定 pytest 版本）用 `requirements-dev.txt`：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pip install -e . --no-deps
```

打开 `.env`，填入 DeepSeek 控制台申请的 `LLM_API_KEY`。`LLM_BASE_URL` 不要以 `/` 结尾。

`pip install -e .` 让 `python -m agent_app` 能导入 `src/agent_app`。

记忆和知识库需要 Postgres；向量检索还需要 Weaviate。一条命令拉齐（映射 `5432`、`8080`、`50051`，和 `.env.example` 默认地址一致）：

```powershell
docker compose up -d
```

Windows 上如果 `docker` 不在 PATH，用 `wsl docker compose up -d`。本机已有同名容器 `agent-memory-pg` / `weaviate` 时先停掉再起。停服务：`docker compose down`（加 `-v` 会清数据卷）。

## HTTP

聊天走任务式接口：提交立即 `202`，客户端轮询查询。执行在 **API 进程内的有界线程池**，不要加 `--workers`（会话锁是进程内的，多进程不会共享）。启动会走和 CLI 相同的 `build_deps`（需要合法 `.env`）：

```powershell
.\.venv\Scripts\python.exe -m uvicorn agent_app.api.main:app --host 127.0.0.1 --port 8000 --log-config deploy/uvicorn-logging.json
```

`APP_ENV=prod` 时必须 `TASK_STORE=postgres`、`CHECKPOINTER=postgres` 且配置非空 `API_KEY`，否则进程启动失败。`dev` / `test` 允许内存任务表。

业务接口请求头带 `X-API-Key`（值来自 `.env` 的 `API_KEY`）。`POST /v1/chat` 和 `POST /v1/resume` **必须**带 `Idempotency-Key`（1–128 位字母、数字、`.`、`_`、`-`）。同一调用方、同一接口、同一 key：内容相同则重放同一任务（仍 202），内容不同则 409 `idempotency_conflict`。并发同 key 的重放依赖单进程内锁；多 worker 不在范围内。`API_KEY` 为空时 `/healthz`、`/readyz` 仍可用，其它接口返回 401。租户 / 店铺 / 操作人只来自配置，不要放进请求体。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 探活，不鉴权，不查外部依赖 |
| GET | `/readyz` | 任务存储 `ping`；失败 503 |
| GET | `/metrics` | Prometheus 文本；需要 API Key |
| POST | `/v1/chat` | 提问；可选 `session_id`；`202` + 任务快照 |
| GET | `/v1/tasks` | 按 `session_id` 列表，可选 `status` / `limit` / `cursor` |
| GET | `/v1/tasks/{task_id}` | 查询状态；完成带 `answer`，等待带 `interrupt` 与 `waiting_expires_at` |
| POST | `/v1/tasks/{task_id}/resume` | 提交口径选择 |
| POST | `/v1/tasks/{task_id}/cancel` | 取消 `waiting` 任务（`running` 不能取消） |

状态：`running` / `waiting` / `completed` / `cancelled` / `failed` / `expired`。同一 `session_id` 同时只允许一个 `running` 或 `waiting`；`expired` 不再阻塞。全局并发满返回 429。失败任务的 `error` 固定为「任务执行失败」。

API 任务有进程 `owner` 和租约：心跳续租；进程崩溃后租约到期，清理器把 `running` 标为 `failed`（**不自动重跑**）。API 任务进入 `waiting` 时写入 `waiting_expires_at`，过期变为 `expired`。CLI 任务不带租约，清理器不处理；CLI 对账也跳过带租约的 API 任务。同一 session 不要同时跑 API 和 CLI。

```powershell
Invoke-RestMethod http://127.0.0.1:8000/healthz
$headers = @{ "X-API-Key" = "你的 API_KEY"; "Idempotency-Key" = "chat-1" }
$body = @{ question = "12*(3+4) 等于多少"; session_id = "s-1" } | ConvertTo-Json
$task = Invoke-RestMethod -Method Post http://127.0.0.1:8000/v1/chat -Headers $headers -ContentType "application/json" -Body $body
Invoke-RestMethod http://127.0.0.1:8000/v1/tasks/$($task.task_id) -Headers @{ "X-API-Key" = "你的 API_KEY" }
Invoke-RestMethod "http://127.0.0.1:8000/v1/tasks?session_id=s-1" -Headers @{ "X-API-Key" = "你的 API_KEY" }
```

命令行 `python -m agent_app` 行为不变。

## 运行

```powershell
.\.venv\Scripts\python.exe -m agent_app "12*(3+4) 等于多少"
.\.venv\Scripts\python.exe -m agent_app --verbose "12*(3+4) 等于多少"
.\.venv\Scripts\python.exe -m agent_app --interactive
```

- 单次提问只把最终回答打到标准输出。
- `--verbose` 打印记忆状态和 `task_id`。
- 不带问题或使用 `--interactive` 时进入问答，输入 `/exit` 退出。同一 `--session` 保留最近 10 对（1 问 + 1 答为一对）；关机后续聊必须显式传同一个 `--session`。
- 多口径暂停后进程退出：`python -m agent_app --session S --list-tasks`，再用 `--resume TASK_ID`（可加 `--choice 1`）。交互里 `/tasks`、`/resume`、`/cancel`。管道 stdin 结束时保持 waiting，退出码 0。
- 单对超过 2000 字符时，用模型浓缩成「原话 + 摘要」再入窗。
- `--no-memory` 关闭长期记忆读写，短期窗口照常（有 PG 时短期仍落库）。
- `--no-recall` 关闭短期窗口和长期记忆注入（仍会写入）；交互中用 `/off`、`/on` 切换，`/status` 查看。
- `--verbose` 会打印一行记忆状态，例如 `记忆：长期=PG(agent_memory) | 窗口=10 轮 | 注入上限=3000 token | 召回=开`。
- `--show-memory` 打印当前租户/店铺的长期条目和窗口快照。
- 未配置 Key 时打印修复指引，退出码为 1，不输出 traceback。
- 工具循环达到 `AGENT_MAX_STEPS` 时提示可能存在死循环，退出码为 2。

默认模型是 `deepseek-flash`。名字里带 `reasoner` 的模型会在启动时被拒绝。

## 记忆

图入口先注入记忆，再由 `semantic_gate` 分流指标问题和普通问题：

```
START → memory_gate → semantic_gate
                         ├─ metric    → metric_query → answer → END
                         ├─ ambiguous → clarify → wait_choice ──interrupt──→ apply_choice
                         │                                              ├─ metric / 再澄清 / refuse
                         ├─ none      → refuse → END
                         └─ general   → agent ⇄ tools → END
```

多口径时图会停在 `wait_choice`，交互里直接回复名称、`metric_id`、序号或「第一个」。`--no-interrupt` 或 `INTERRUPT_ENABLED=false` 时仍是列出候选后结束。默认检查点是进程内 `InMemorySaver`，任务表在内存；`CHECKPOINTER=postgres` 且 `TASK_STORE=postgres` 时，`task_id` 当 `thread_id`，关机后可用 `--session` + `--list-tasks` / `--resume` / `--cancel` 接着选。记忆仍按 `session_id`，完成才写入。启动时 `reconcile_running` 只把当前 `--session` 里**没有租约**的 CLI running 标 failed（waiting 与 API 租约任务不动）；同一会话不要同时开 CLI 和 API，也不要开两个 CLI 进程。

- **短期**：全部轮次写入 `memory_turn`；内存只保留最近 10 轮。召回先读内存，进程冷启动按 `--session` 从 PG 恢复窗口。不传 `--session` 只保证当前进程。
- **长期**：按租户/店铺共享。`memory_batch` 只追加每 10 轮的归纳；`memory_entry` 保存当前态，同 key 以时间最新覆盖。换会话仍能召回店铺规矩。满 10 轮写入后若进程中断，下次加载同一会话会补跑归纳。
- **召回**：默认短期 + 长期；注入上限 3000 token；`memory_recall=False` 或 `--no-recall` 两者都不注入，仍会写入。`/off` 同此。
- **写入**：图外 `MemoryCurator.after_turn`：短期先 PG 后内存；长期每 10 轮批量。图内只有只读的 `memory_gate`。
- `POSTGRES_DSN` 留空时短、长期都不落库，进程内窗口仍可用。

## 语义层

四个认证收入口径在 `src/agent_app/semantic/metrics/`：GMV、签收收入、确认收入、回款。指标问题由 `semantic_gate` 接管：多候选必须用户选，单候选由 `metric_query` 执行认证 SQL。agent 只保留 `calculator` / `now`。

`SEMANTIC_ENABLED=false` 时所有问题走普通 ReAct。gate 分类不是 100%：误判为普通问题时代理没有指标工具，不会查错口径，但仍可能口头编数。查过数的轮次，`answer_metric` 会用代码把指标 ID、定义、时间、结果钉进最后一条 `AIMessage`（也因此会进记忆），不依赖模型自觉。宿主「口径信息」卡片只做兜底：正文已经带齐口径则不再追加。`ANSWER_CARD_ENABLED=false` 只关卡片，不影响 `AIMessage` 里的口径。详见 `语义层-能力边界.md`。

```powershell
# 灌 8 行金样例（2026-11：GMV 9400 / 签收 7800 / 确认 3300 / 回款 6730）
.\.venv\Scripts\python.exe scripts\seed_semantic_demo.py

# 不调模型：演示别名匹配与四口径（无 PG 时打印预期值）
.\.venv\Scripts\python.exe scripts\demo_semantic.py

# 单测；有 PG 时集成测试会自己建表并灌金样例
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration -q
```

## 真实进程故障演练

需要**专用测试库**（例如 `agent_e2e`），不要指向生产库或日常开发库。测试会写入任务、checkpoint、记忆，并覆盖 `demo/store-1` 的语义样例；B4 会 `pg_terminate_backend` 杀掉测试库里 API 的连接，必须串行跑。只替换 LLM 为本地假服务，启动真实 uvicorn + 真实 Postgres，`APP_ENV=prod`。不要加 `--workers`。

用现有 Compose 的 Postgres 建库（密码来自 `.env`，不要写进命令历史之外的文件）：

```powershell
wsl docker exec -e PGPASSWORD=$env:POSTGRES_PASSWORD agent-memory-pg `
  psql -U agent -d postgres -c "CREATE DATABASE agent_e2e;"
$env:E2E_POSTGRES_DSN = "postgresql://agent:<password>@127.0.0.1:5432/agent_e2e"
.\.venv\Scripts\python.exe -m pytest -m e2e -q
```

失败时看对应测试临时目录里的 `api.log`（pytest 的 `tmp_path`）；启动 API 必须带 `--log-config deploy/uvicorn-logging.json`，否则 `task_submit` 等 INFO 可能不可见。

## CI 与离线评测

GitHub Actions 在 PR / `main` / `v*` tag 上跑四类门禁：`quality`（ruff、mypy、单元测试）、`integration`（真实 Postgres）、`e2e`（真实 API 进程 + 假 LLM）、`evals`（语义路由、FTS 检索基线、工具选择 cassette 回放）。CI **不**调用真实 LLM、embedding、Weaviate 或外部 MCP。

本地复现：

```powershell
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m mypy src/agent_app
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m pytest -m integration -q

# 离线评测用专用库，不要指向生产库
$env:POSTGRES_DSN = "postgresql://agent:<password>@127.0.0.1:5432/agent_eval"
$env:EMBEDDING_ENABLED = "false"
.\.venv\Scripts\python.exe scripts\seed_semantic_demo.py
$kb = (.\.venv\Scripts\python.exe scripts\seed_eval_kb.py).Trim()
$env:KB_IDS = $kb
.\.venv\Scripts\python.exe scripts\eval_semantic_routing.py
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode fts --kb-id $kb --baseline evals\retrieval_baseline.json
.\.venv\Scripts\python.exe scripts\eval_tool_selection.py --model-mode replay --cases evals\tool_selection_ci.json --cassette evals\cassettes\tool_selection.json
```

改了系统提示、工具定义或技能正文后，需要在本地用真实模型重录工具选择 cassette（不要在 CI 里录）：

```powershell
# 先准备 semantic / KB fixture，并设置 KB_IDS；使用真实 LLM_API_KEY
.\.venv\Scripts\python.exe scripts\eval_tool_selection.py --record `
  --cases evals\tool_selection_ci.json `
  --cassette evals\cassettes\tool_selection.json
```

cassette 只保存模型文本和 tool_calls，不含密钥。MCP 两个用例不在 PR CI 中。

## 生产部署与压测

根目录 `docker-compose.yml` 只给本地开发用的 Postgres/Weaviate。生产栈在 `deploy/compose.prod.yml`：Caddy 对外 80/443，API / Postgres / Weaviate / Prometheus / Alertmanager 不进公网。密钥用 Docker secrets，不要写进 Compose 或镜像。

**代码验收**和**环境就绪**分开：Compose/镜像/规则可以先合入；没有真实 `SITE_ADDRESS`、`ACME_EMAIL`、Alertmanager webhook 之前，不算生产可上线。占位 `api.example.com` / `your-webhook.example` 不能申请证书、不能送达告警，也不要提交真实值。

本轮生产 Compose **只保证核心聊天链路**。默认 `EMBEDDING_ENABLED=false`、`MCP_CONFIG=`，不挂载 `DASHSCOPE_API_KEY` / `EMBEDDING_API_KEY`，缺少可选 secret 时默认配置仍应能启动。启用能力用 overlay，不要改 base 文件：

```powershell
# 只启用 MCP（需 deploy/secrets/dashscope_api_key；MCP_CONFIG=/app/mcp_servers.json）
docker compose -f deploy/compose.prod.yml -f deploy/compose.mcp.yml --env-file deploy/.env up -d --build
# 只启用 Embedding（需 deploy/secrets/embedding_api_key）
docker compose -f deploy/compose.prod.yml -f deploy/compose.embedding.yml --env-file deploy/.env up -d --build
# 同时启用：两个 -f overlay 都加上
```

构建默认走官方 PyPI。国内网络可加 `--build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple`，或在 `deploy/.env` 设 `PIP_INDEX_URL`。

Docker 29 + WSL 上内嵌 DNS `127.0.0.11` 可能超时，因此 Compose 固定了 `172.30.20.0/24`（生产）和 `172.30.10.0/24`（压测），并用 `extra_hosts` 写入 `/etc/hosts`。网段冲突时改这两个网段和对应 IP。Linux 上 Docker DNS 正常则可删掉 `ipam` / `ipv4_address` / `extra_hosts`，改回服务名解析。单副本、IP 随 compose 文件写死；不要在这套静态 IP 上扩副本。

```powershell
# 先停开发栈，避免卷和端口混用
# 准备 deploy/.env（从 deploy/.env.example 复制）和 deploy/secrets/*（权限 600）
# 复制 deploy/alertmanager/alertmanager.yml.example 为 deploy/alertmanager/alertmanager.yml，并换成真实 webhook
.\.venv\Scripts\python.exe scripts\check_deploy.py
docker compose -f deploy/compose.prod.yml --env-file deploy/.env up -d --build
```

目标拓扑：**1×API（`API_MAX_CONCURRENCY=12`，单 uvicorn）+ 1×知识库 worker**（同镜像、不同命令，不进 Caddy）。会话锁/幂等仍在 API 进程内；知识库入库/索引由 worker 串行领取 Postgres `kb_job`，不引入 Redis/Celery，不加第二 API 进程。

压测用独立项目 `deploy/compose.loadtest.yml`：API + Postgres + 假 LLM + Weaviate + kb-worker，直连 `127.0.0.1:8001`，不走 Caddy，不用生产密钥。客户端并发等于容量上限时，任务终态写入后槽位要等收尾才释放，仍可能看到少量 429；429 不计任务失败，客户端应退避重试，不要为此改状态机。

```powershell
Copy-Item deploy\loadtest\.env.loadtest.example deploy\loadtest\.env.loadtest
docker compose -f deploy/compose.loadtest.yml --env-file deploy/loadtest/.env.loadtest up -d --build
# 可选：灌文档并入队 index，观察 API 12 并发与 kb-worker 并行
# 在 deploy 目录执行（WSL）：docker compose -f compose.loadtest.yml --env-file loadtest/.env.loadtest exec -T kb-worker python /app/seed_kb_index_job.py
$sha = (git rev-parse --short HEAD).Trim()
$digest = docker image inspect --format "{{.Id}}" agent-harness-api:0.3.0
# Windows 上 Docker 只在 WSL 里时，把上一行换成：wsl docker image inspect --format "{{.Id}}" agent-harness-api:0.3.0
.\.venv\Scripts\python.exe scripts\loadtest_api.py --base-url http://127.0.0.1:8001 --api-key loadtest-api-key --requests 12 --concurrency 12 --fresh-metrics --git-sha $sha --image-tag agent-harness-api:0.3.0 --image-digest $digest --output docs\loadtest-c12-with-kb-worker.json
```

假 LLM 的 12 并发 API-only 基线见 [docs/loadtest-c12.md](docs/loadtest-c12.md)；与 kb-worker 并行的联合压测见 [docs/loadtest-c12-with-kb-worker.md](docs/loadtest-c12-with-kb-worker.md)。D4 真实模型补测（20 请求、并发 4）见 [docs/loadtest-d4-real-assessment.md](docs/loadtest-d4-real-assessment.md)；那是旧基线，不能代替 12 并发或「API+KB worker」结论。

生产启用真实 Embedding 时：`-f deploy/compose.prod.yml -f deploy/compose.embedding.yml`（会同时给 api 与 kb-worker 注入 `embedding_api_key`）。知识库 Markdown 默认只读挂载仓库 `knowledge/`；可写上传目录为卷 `prod_kb_data`（容器内 `/data/knowledge-uploads`，按需把 `KB_DATA_ROOT` 指过去）。

## 数据备份与恢复（最小版）

本地/演示环境的最小备份方案：在 WSL 中执行 `sh scripts/backup_postgres.sh` 生成整个 Postgres 数据库的 `pg_dump` 备份（包含任务表、幂等表、记忆表和 checkpoint 表），再用 `sh scripts/restore_postgres_drill.sh backups/postgres/<file>.dump` 恢复到临时库并做逐表行数核对。备份保存在 Docker 数据卷之外，默认保留最近 7 份；备份文件包含业务数据，不要提交到 Git。

完整策略、范围、限制和本次演练记录见 [docs/postgres-backup-restore.md](docs/postgres-backup-restore.md)。

## 技能

`SKILLS_DIR` 的相对路径按项目根解析，与从哪个目录启动无关；空则不启用。每个子目录一份 `SKILL.md`，frontmatter 要有 `name` 和 `description`。启动时不读文件；第一次拼目录或调用 `skill` 时扫描，改文件需重启进程。目录不存在、为空、或没有 `*/SKILL.md` 时，不注册 `skill` 工具、提示词不加目录。

```text
skills/
├── refund-answer/SKILL.md
├── discount-calc/SKILL.md
└── complaint-reply/SKILL.md
```

新增：在 `skills/<name>/` 放 `SKILL.md`，重启后再问。模型只看到 name + description，正文只在调用 `skill` 后进入上下文。不执行技能里的脚本。

## MCP

`MCP_CONFIG` 指向项目根下的 JSON 配置（例如 `mcp_servers.json`）。留空则不启用、不读文件、不联网。进程内一个后台事件循环线程，每个 server 常驻一个 Client；同步工具调用经 `run_coroutine_threadsafe` 复用该连接。本地名是 `mcp_{server}_{tool}`（非法字符换成 `_`）；调用远端仍用原工具名。`tools/list` 会跟完 `next_cursor`。单台发现失败最多重试 2 次（共 3 次尝试，退避 0.5s / 1.0s，总预算 20 秒），然后 warning 并跳过它，其它 server 和本地工具不受影响。调用失败返回以「错误：」开头的文本。每次 MCP 调用记一条日志（server、远端工具名、ok、duration_ms、result_chars；失败另加 error_type），成功 INFO、失败 WARNING，不记参数、headers 和 Key；成功日志用 `--verbose` 查看。进程退出时关闭 host；运行中断线不会自动重连，需要重启进程。改配置或密钥后也要重启。

每个 server 必须配置 `tools`（远端原名，不带 `mcp_` 前缀）。不写或写 `[]`：默认拒绝，不发现、不暴露。含 `"*"`：暴露该 server 发现到的全部工具。其它情况只暴露列出的名字。鉴权头写在 JSON 里，值用 `${VAR}` 从 `.env` / 进程环境展开；密钥不要写进 JSON。缺变量时跳过该 server。`DASHSCOPE_API_KEY` 是百炼 Key，不是 `LLM_API_KEY`。

```json
{
  "servers": {
    "deepwiki": {
      "url": "https://mcp.deepwiki.com/mcp",
      "tools": ["read_wiki_structure", "read_wiki_contents", "ask_wiki_question"]
    },
    "bailian": {
      "url": "https://dashscope.aliyuncs.com/api/v1/mcps/WebSearch/mcp",
      "headers": { "Authorization": "Bearer ${DASHSCOPE_API_KEY}" },
      "tools": ["bailian_web_search"]
    }
  }
}
```

```powershell
.\.venv\Scripts\python.exe scripts\verify_mcp.py
.\.venv\Scripts\python.exe scripts\verify_skills.py "用百炼的联网搜索工具查一下 LangGraph 是什么"
```

## 扩展

新增一种智能体时，只加一个带装饰器的构建函数，并在使用前导入该模块。`container.py` 不用改。

```python
from langgraph.graph import END, START, StateGraph

from agent_app.deps import Deps
from agent_app.factory import AgentFactory
from agent_app.graph.state import AgentState


@AgentFactory.register("planner")
def build_planner(deps: Deps):
    g = StateGraph(AgentState)
    g.add_edge(START, END)
    return g.compile()
```

然后调用 `AgentFactory.create("planner", deps)`。
