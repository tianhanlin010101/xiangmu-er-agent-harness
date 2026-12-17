# 部署与可观测方案：Docker、HTTPS、Prometheus 与压测

> 交接对象：Cursor。本文只给实施方案，不直接改业务代码。
>
> 前置：当前 CI 提交尚未 push/合并，也还没有 `v0.2.0` tag。建议先完成上一轮的 PR → GitHub Actions 全绿 → 合并 → tag，再开始本轮。本轮作为独立分支，版本建议 `0.3.0`；不要和未验收的 CI 提交混在一起发布。

## 0. 目标与边界

目标：

- 给 API 提供可复现的 Docker 镜像和 Compose 服务；
- 对外只暴露 Caddy 的 80/443，由 Caddy 自动申请 HTTPS 证书；
- 敏感配置用 Docker secrets 注入，不进入源码、镜像、Compose 明文；
- Prometheus 能认证抓取 `/metrics`；
- 配好任务失败率、执行过慢/租约超时、waiting 积压等告警；
- 用假 LLM 做一次可重复的小流量压测，记录 P95、最大并发、失败率。

边界：

- 单机 Docker Compose，单 uvicorn 进程；不引入 `--workers`、多副本、Kubernetes。
- 现有根目录 `docker-compose.yml` 是本地开发基础设施，保持不动；本轮新增生产 Compose，不破坏本地开发流程。
- Weaviate 只在生产 Compose 内网提供服务，不暴露端口；向量检索未开启时它只是空转。
- 本轮不做：Grafana 大盘、日志中心、限流/WAF、数据库备份、任务硬超时、worker 拆分。任务硬超时的问题单独处理。

---

## 1. API 镜像（Dockerfile）

### 1.1 镜像内容

新增根目录 `Dockerfile`，建议：

```dockerfile
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN useradd --uid 10001 --create-home appuser

COPY pyproject.toml requirements.txt ./
RUN pip install --upgrade pip \
    && pip install -r requirements.txt

COPY src ./src
RUN pip install --no-deps .

# 运行时需要的项目文件；不要 COPY . .
COPY skills ./skills
COPY mcp_servers.json ./mcp_servers.json
COPY deploy/uvicorn-logging.json ./deploy/uvicorn-logging.json
COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["python", "-m", "uvicorn", "agent_app.api.main:app", \
     "--host", "0.0.0.0", "--port", "8000", \
     "--log-config", "deploy/uvicorn-logging.json"]
```

要求：

- 不加 `--reload`，不加 `--workers`。
- 不把 `.env`、`tests/`、`evals/`、`.venv/`、`deploy/secrets/` 复制进镜像。
- 使用非 root 用户。
- 日志仍输出到容器 stdout/stderr，由 Docker 收集。
- 不复制 `requirements.lock.txt`。该文件当前是 UTF-16LE BOM、含旧的自引用和 `pywin32`，不能用于 Linux 镜像；本轮用 `requirements.txt`，镜像 tag 作为发布标识。依赖锁定作为后续事项处理。
- 基础镜像版本建议固定 tag；如果团队要求更高可复现性，再固定 digest。

### 1.2 `.dockerignore`

新增 `.dockerignore`，至少排除：

```text
.git
.gitignore
.venv
__pycache__
*.py[cod]
.pytest_cache
.mypy_cache
.ruff_cache
.env
.env.*
deploy/.env*
deploy/secrets
tests
evals
reports
docs
*.md
```

注意不要误排除：

- `skills/`
- `mcp_servers.json`
- `deploy/uvicorn-logging.json`
- `deploy/docker-entrypoint.sh`
- `src/`

### 1.3 关键路径问题（必须处理）

当前 `Settings.PROJECT_ROOT = Path(__file__).resolve().parents[2]`：

- 在源码/可编辑安装下是项目根目录；
- 在 Docker 的非编辑安装下会变成 `site-packages` 上层目录，导致默认 `SKILLS_DIR=skills`、`MCP_CONFIG=mcp_servers.json` 解析到错误位置；
- 容器里也不会使用 `.env`，必须靠环境变量/secrets。

所以生产 Compose 必须显式设置：

```text
SKILLS_DIR=/app/skills
MCP_CONFIG=/app/mcp_servers.json   # 不启用 MCP 时留空
```

不要依赖容器里的相对路径，也不要把 `.env` 放进镜像。

### 1.4 secrets 入口脚本

新增 `deploy/docker-entrypoint.sh`，在启动前把 Docker secrets 写进环境变量：

```sh
#!/bin/sh
set -eu

if [ -f /run/secrets/api_key ]; then
  API_KEY="$(cat /run/secrets/api_key)"; export API_KEY
fi
if [ -f /run/secrets/llm_api_key ]; then
  LLM_API_KEY="$(cat /run/secrets/llm_api_key)"; export LLM_API_KEY
fi
if [ -f /run/secrets/dashscope_api_key ]; then
  DASHSCOPE_API_KEY="$(cat /run/secrets/dashscope_api_key)"; export DASHSCOPE_API_KEY
fi
if [ -f /run/secrets/embedding_api_key ]; then
  EMBEDDING_API_KEY="$(cat /run/secrets/embedding_api_key)"; export EMBEDDING_API_KEY
fi
if [ -f /run/secrets/postgres_dsn ]; then
  POSTGRES_DSN="$(cat /run/secrets/postgres_dsn)"; export POSTGRES_DSN
  CHECKPOINT_DSN="${CHECKPOINT_DSN:-$POSTGRES_DSN}"; export CHECKPOINT_DSN
fi

exec "$@"
```

要求：

- 不打印密钥。
- 文件不存在时保留环境变量，方便本地/压测环境不用 secrets 启动。
- 脚本必须是 **LF、无 BOM**；建议在 `.gitattributes` 增加：

  ```text
  *.sh text eol=lf
  ```

- `exec "$@"` 让 uvicorn 保持 PID 1，正确接收 SIGTERM。

### 1.5 健康检查

Compose 里给 API 定义健康检查，命中现有 `/readyz`：

```yaml
healthcheck:
  test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=3)"]
  interval: 15s
  timeout: 5s
  retries: 5
  start_period: 30s
```

不要依赖镜像内的 `curl`。`/readyz` 目前只检查任务存储，不检查模型或 MCP，这与现有实现一致。

---

## 2. 生产 Compose

新增 `deploy/compose.prod.yml`，和根目录开发用 `docker-compose.yml` 分开。

### 2.1 服务拓扑

```text
Internet -> Caddy(80/443, HTTPS) -> api:8000
                                      |-> postgres:5432
                                      |-> weaviate:8080

prometheus -> api:8000/metrics (X-API-Key)
prometheus -> alertmanager:9093
```

只发布 Caddy 的 80/443。默认不发布：

- API 8000
- Postgres 5432
- Weaviate 8080/50051
- Prometheus 9090
- Alertmanager 9093

Prometheus/Alertmanager 可以只绑定 `127.0.0.1` 便于本机运维和 SSH 隧道；不要绑定 `0.0.0.0`。如果服务器不允许任何额外端口，连本机端口也不发布，运维改用 `docker compose exec`。

### 2.2 服务清单

- `api`：构建根目录 `Dockerfile`，无宿主机端口；依赖 Postgres healthy；挂载 secrets；healthcheck；`stop_grace_period` 大于 `API_SHUTDOWN_TIMEOUT`。
- `postgres`：`postgres:16`，内部网络，卷持久化；`POSTGRES_PASSWORD_FILE=/run/secrets/postgres_password`；不发布端口。
- `weaviate`：沿用现有版本和卷，不发布端口；健康检查沿用现有配置。
- `caddy`：`caddy:2` 的固定 tag；挂 `Caddyfile`、`caddy_data`、`caddy_config`；发布 80/443；通过环境变量传入 `SITE_ADDRESS`、`ACME_EMAIL`；`depends_on: api: condition: service_healthy`。
- `prometheus`：`prom/prometheus:v3.13.7`（LTS）；挂配置文件、规则文件、数据卷；挂载 secret `api_key`；可选本机 9090。
- `alertmanager`：`prom/alertmanager:v0.35.1`；挂配置文件、数据卷；可选本机 9093。

生产 Compose 应设置：

```text
APP_ENV=prod
TASK_STORE=postgres
CHECKPOINTER=postgres
API_TENANT_ID=...
API_STORE_ID=...
API_MAX_CONCURRENCY=...
SKILLS_DIR=/app/skills
MCP_CONFIG=/app/mcp_servers.json 或空
```

`LLM_BASE_URL`、`LLM_MODEL`、`LLM_PROVIDER` 等非敏感项从部署环境注入；`API_KEY`、`LLM_API_KEY`、Postgres 密码、DSN 只通过 secrets。

### 2.3 secrets

建议使用 Docker Compose secrets，文件放在本机、不进 Git：

```yaml
secrets:
  api_key:
    file: ./secrets/api_key
  llm_api_key:
    file: ./secrets/llm_api_key
  postgres_dsn:
    file: ./secrets/postgres_dsn
  postgres_password:
    file: ./secrets/postgres_password
  # 可选
  dashscope_api_key:
    file: ./secrets/dashscope_api_key
  embedding_api_key:
    file: ./secrets/embedding_api_key
```

挂载关系：

- `api`：`api_key`、`llm_api_key`、`postgres_dsn`（以及可选的 DashScope/Embedding key）。API 不需要也不应再挂载 `postgres_password` 文件，DSN 已经包含连接信息。
- `postgres`：`postgres_password`，通过 `POSTGRES_PASSWORD_FILE` 使用。
- `prometheus`：只挂 `api_key`，用于 `/metrics` 的 `X-API-Key`。
- `caddy`：不需要任何密钥。

创建示例（在 Linux/macOS 上执行，文件权限 600）：

```sh
mkdir -p deploy/secrets
printf '%s' '...' > deploy/secrets/api_key
printf '%s' '...' > deploy/secrets/llm_api_key
printf '%s' 'postgresql://agent:...@postgres:5432/agent_memory' > deploy/secrets/postgres_dsn
printf '%s' '...' > deploy/secrets/postgres_password
chmod 600 deploy/secrets/*
```

`deploy/secrets/` 要加入 `.gitignore`。如果修改数据库密码，`postgres_password` 和 `postgres_dsn` 必须同步更新；更新 secret 文件后需要重建相关容器（`docker compose ... up -d --force-recreate postgres api prometheus`），不是热生效。

非敏感配置放 `deploy/.env`，提供 `deploy/.env.example`，至少包括：

```text
SITE_ADDRESS=api.example.com
ACME_EMAIL=ops@example.com
API_TENANT_ID=demo
API_STORE_ID=store-1
API_MAX_CONCURRENCY=2
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_MODEL=deepseek-flash
EMBEDDING_ENABLED=false
WEAVIATE_URL=http://weaviate:8080
WEAVIATE_GRPC_PORT=50051
```

不要把 API_KEY 写进这个文件。

### 2.4 启动方式

```sh
docker compose -f deploy/compose.prod.yml --env-file deploy/.env up -d --build
```

先确保根目录旧 `docker-compose.yml` 启动的开发服务已经停止，避免占用 5432/8080 或混淆数据卷。

---

## 3. Caddy：反向代理与 HTTPS

新增 `deploy/Caddyfile`：

```caddyfile
{
    email {$ACME_EMAIL}
    admin off
}

{$SITE_ADDRESS} {
    encode zstd gzip

    request_body {
        max_size 1MB
    }

    reverse_proxy api:8000

    header {
        X-Content-Type-Options "nosniff"
        X-Frame-Options "DENY"
        Referrer-Policy "no-referrer"
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        -Server
    }

    log {
        output stdout
        format json
    }
}
```

要求：

- 生产环境 `SITE_ADDRESS` 必须是解析到本机的域名；`ACME_EMAIL` 接收证书通知。
- Caddy 自动处理 HTTP→HTTPS 和证书续期，不需要 certbot。
- 只公开 80/443；API 不发布宿主机端口。
- 默认透传 `X-API-Key`、`Idempotency-Key` 以及其他业务头。
- Caddy 不解析、不记录 API Key。不要开启记录请求头的日志。
- Caddy 不需要知道 API Key；认证由 API 自己做。
- 不默认屏蔽 `/metrics`。它仍由 API Key 保护；Prometheus 走内网直接抓 API。若确定只允许内网抓取，可在 Caddy 另加 `@metrics path /metrics` + 返回 404 的规则，但这会改变现有可通过公网访问的接口行为，需明确接受。
- 建议同时确认 Caddy 容器使用的 Caddy 版本固定，不要一直用 `latest`。
- 本地没有公网域名时，另做仅本机用的 Caddyfile（`tls internal`）并信任本地 CA；不要把 localhost/内部证书当作生产 HTTPS 验收。

### 3.1 HTTPS 验收

1. DNS A/AAAA 指向服务器。
2. 服务器安全组和防火墙放行 80、443。
3. 启动后查看 Caddy 日志，确认证书签发成功。
4. `curl -I https://api.example.com/healthz` 应返回 200，且是有效证书；HTTP 会自动跳转 HTTPS。
5. 不要将 PostgreSQL、Weaviate、Prometheus、Alertmanager 暴露到公网。

---

## 4. Prometheus

### 4.1 版本与抓取认证

使用 `prom/prometheus:v3.13.7`（LTS）。该版本的 scrape 配置支持 `http_headers`，并支持用 `files:` 从文件中读取 header 值，因此不需要把 API Key 写进 `prometheus.yml`。

官方配置说明：<https://prometheus.io/docs/prometheus/latest/configuration/configuration/>

`deploy/prometheus/prometheus.yml` 关键部分：

```yaml
global:
  scrape_interval: 15s
  evaluation_interval: 15s

rule_files:
  - /etc/prometheus/rules/*.yml

alerting:
  alertmanagers:
    - static_configs:
        - targets: ["alertmanager:9093"]

scrape_configs:
  - job_name: agent-api
    scheme: http
    metrics_path: /metrics
    http_headers:
      X-API-Key:
        files:
          - /run/secrets/api_key
    static_configs:
      - targets: ["api:8000"]
```

要点：

- Prometheus 在内部网络直连 `api:8000`，不需要经过 Caddy，也不需要在 Caddy 里注入 Key。
- `api_key` 这个 secret 同时挂载给 API 和 Prometheus，避免密钥不一致。
- 建议 secret 文件用 `printf '%s'` 写入，避免尾部换行；若使用换行，确保抓取正常。
- 不要把 `/metrics` 的 API Key 写进配置文件或镜像。
- 不要把 Prometheus 公网暴露。运维需要看 UI 时，只绑定 `127.0.0.1:9090` 或走 SSH 隧道。
- Prometheus 的数据保留时间和卷大小按部署机器容量设置，默认不够用时再调整。

### 4.2 必须先修指标分桶

当前 `agent_task_execution_duration_seconds` 和 `agent_http_request_duration_seconds` 使用 Prometheus 默认桶，最大有限桶为 10 秒。**LLM/MCP 任务很容易超过 10 秒，默认桶会让 P95 被压在 10 秒附近，超时告警和压测结果都不可信。**

在 `src/agent_app/api/observability.py` 给两个 Histogram 显式加桶，建议至少：

```python
self.execution_duration = Histogram(
    "agent_task_execution_duration_seconds",
    "一次执行耗时",
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 8, 10, 15, 20, 30, 45, 60, 90, 120, 180, 300),
    registry=self.registry,
)

self.http_duration = Histogram(
    "agent_http_request_duration_seconds",
    "HTTP 耗时",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
    registry=self.registry,
)
```

桶边界根据压测数据再调整。指标名和现有 label 不变。可以补一个单测，检查导出的 bucket 包含 300 秒边界。

### 4.3 告警规则

新增 `deploy/prometheus/rules/agent-api.yml`。以下阈值是初始值，**压测后按 SLO 调整**：

```yaml
groups:
  - name: agent-api
    rules:
      - alert: AgentApiDown
        expr: up{job="agent-api"} == 0
        for: 2m
        labels:
          severity: critical
        annotations:
          summary: "Agent API Prometheus target down"

      - alert: AgentTaskFailureRateHigh
        expr: |
          (
            sum(rate(agent_task_executions_total{outcome="failed"}[5m]))
            /
            sum(rate(agent_task_executions_total[5m]))
          ) > 0.05
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Agent task execution failure rate > 5%"

      - alert: AgentTaskLeaseExpired
        expr: increase(agent_reaper_leases_total[5m]) > 0
        for: 1m
        labels:
          severity: warning
        annotations:
          summary: "Agent task lease was reaped"

      - alert: AgentTaskHeartbeatMiss
        expr: increase(agent_task_heartbeat_miss_total[5m]) > 0
        for: 1m
        labels:
          severity: warning
        annotations:
          summary: "Agent task heartbeat lost ownership/status"

      - alert: AgentTaskHeartbeatErrors
        expr: increase(agent_task_heartbeat_errors_total[5m]) > 5
        for: 5m
        labels:
          severity: warning
        annotations:
          summary: "Agent task heartbeat errors"

      - alert: AgentTaskExecutionSlow
        expr: |
          histogram_quantile(
            0.95,
            sum by (le) (rate(agent_task_execution_duration_seconds_bucket[10m]))
          ) > 30
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Agent task execution P95 > 30s"

      - alert: AgentWaitingBacklog
        expr: sum(agent_tasks_by_status{status="waiting"}) > 20
        for: 15m
        labels:
          severity: warning
        annotations:
          summary: "Agent waiting tasks > 20"

      - alert: AgentWaitingExpired
        expr: increase(agent_reaper_waiting_total[15m]) > 0
        for: 1m
        labels:
          severity: warning
        annotations:
          summary: "Agent waiting tasks expired"

      - alert: AgentHttp5xxRateHigh
        expr: |
          (
            sum(rate(agent_http_requests_total{status=~"5.."}[5m]))
            /
            sum(rate(agent_http_requests_total[5m]))
          ) > 0.05
        for: 10m
        labels:
          severity: warning
        annotations:
          summary: "Agent HTTP 5xx rate > 5%"
```

说明：

- `AgentTaskFailureRateHigh` 统计的是 worker 执行结果，包含 completed/failed/waiting 三类 outcome；等待本身不算失败。
- 因进程崩溃、租约过期而被 reaper 终止的任务没有 `finish_execution`，不在执行失败率分子里，所以单独用 `AgentTaskLeaseExpired` 覆盖。
- **当前系统没有硬性的整任务 wall-clock timeout**。这里的“超时”告警由两部分组成：执行耗时 P95 过高、租约/心跳异常。一个持续续租但永远不结束的任务不会被 10 秒级别默认桶或租约告警完整覆盖；真正硬超时需要后续 worker 拆分时解决，不能在本轮宣称已经实现。
- `AgentTaskExecutionSlow` 使用已完成执行的直方图；等待人工确认的任务不会算作失败。
- 所有阈值先用告警规则验证，再根据压测结果调整，不要把 30 秒、5%、20 个 waiting 当成已经论证的 SLO。
- 要用 `promtool check rules deploy/prometheus/rules/agent-api.yml` 验证语法。

### 4.4 Alertmanager

新增模板 `deploy/alertmanager/alertmanager.yml.example`，部署时复制为 `deploy/alertmanager/alertmanager.yml` 并填入接收端；真实 webhook/邮件凭据不要进 Git。

示例：

```yaml
route:
  receiver: ops
  group_by: [alertname, severity]
  repeat_interval: 4h

receivers:
  - name: ops
    webhook_configs:
      - url: "https://your-webhook.example/..."
        send_resolved: true
```

也可以换成邮件、Slack 等 receiver；由部署人选择。要求：

- 告警规则和路由在仓库中；
- 接收 URL/token 不在仓库；
- 用 `amtool check-config` 验证；
- 通过临时提高阈值、停止 API 或人工构造规则，确认告警能在 Prometheus/Alertmanager 中看到；
- 没有配置接收端时，告警只会出现在 Prometheus/Alertmanager 内部，不会真正通知到人。

---

## 5. 小流量压测

### 5.1 原则

- 不压生产，不用真实 LLM 作为主要容量压测。
- 使用独立的 loadtest Compose 项目：真实 API 镜像 + 真实 Postgres + 假 LLM；不接生产数据库，不用生产 API Key。
- 假 LLM 返回 OpenAI 兼容响应，并加固定延迟（例如 500ms），让并发真正重叠。
- Caddy/HTTPS 用生产栈的 smoke 测试验证；压测栈直连 API，专注 API/PG/任务执行路径。代理层是 202 短请求，不是本轮主要瓶颈。
- 压测脚本应支持 `--base-url`，将来也可以指向 staging；但默认运行在 loadtest 栈。

### 5.2 loadtest Compose 与假模型

新增：

- `deploy/compose.loadtest.yml`
- `deploy/loadtest/fake_llm.py`
- `deploy/loadtest/.env.loadtest.example`

建议服务：

- `postgres`：独立测试库，不发布端口。
- `api`：使用同一个 `Dockerfile` 构建；环境变量使用测试值；发布 `127.0.0.1:8001:8000`；不挂生产 secrets。
- `fake-llm`：`python:3.11-slim` 运行 `fake_llm.py`，不对宿主机发布端口；API 通过 `http://fake-llm:9000/v1` 访问。

测试 API 环境至少要设置：

```text
APP_ENV=prod
TASK_STORE=postgres
CHECKPOINTER=postgres
POSTGRES_DSN=postgresql://...@postgres:5432/agent_loadtest
CHECKPOINT_DSN=同上
API_KEY=<仅测试用 key>
LLM_API_KEY=loadtest-key
LLM_BASE_URL=http://fake-llm:9000/v1
SKILLS_DIR=/app/skills
MCP_CONFIG=
EMBEDDING_ENABLED=false
KB_IDS=
SEMANTIC_ENABLED=false
API_MAX_CONCURRENCY=4
```

测试 API Key 和测试 DSN 放 `.env.loadtest`，该文件不进 Git；`.env.loadtest.example` 只留占位符。生产 Compose 的 secrets 不参与压测。

假 LLM：

- 使用标准库 `ThreadingHTTPServer` 实现 OpenAI Chat Completions 响应；
- 可配置 `--delay-ms`；
- 支持并发请求；
- 只为压测服务，不进入生产镜像。

### 5.3 压测脚本

新增 `scripts/loadtest_api.py`：

- 使用现有 `httpx`，异步并发。
- 输入：`--base-url`、`--api-key`、`--requests`、`--concurrency`、`--timeout`、`--output`。
- 每个任务使用唯一 `session_id` 和唯一 `Idempotency-Key`。
- `POST /v1/chat` 后轮询 `GET /v1/tasks/{id}`，直到到达终态或超时。
- 运行期间定期抓取 `/metrics`（带 API Key），采样 `agent_task_executions_in_flight`，记录观测到的最大并发。
- 汇总：
  - HTTP POST 延迟 P50/P95；
  - 任务端到端延迟 P50/P95；
  - 服务端 `agent_task_execution_duration_seconds` 直方图 P95（需要自定义桶）；
  - 执行失败率：failed / 到达终态的执行数；
  - 429 数量（容量拒绝，单独统计，不混入任务失败率）；
  - 超时未到终态的任务数。
- 输出 JSON 和 Markdown 报告；报告不得包含 API Key。
- 允许 `--base-url` 指向 staging；若进程不是新启动的，服务端直方图会包含历史样本，报告中要注明或改用时间窗口数据。

### 5.4 一次压测的建议配置

第一轮：

```text
requests=40
concurrency=4
API_MAX_CONCURRENCY=4
fake LLM delay=500ms
```

这一步同时验证：

- `agent_task_executions_in_flight` 最大观测值是否接近 4；
- 在配置并发下是否出现 429 或执行失败；
- P95 和是否发生任务卡住。

可以再做一次 burst（例如 concurrency=8），预期超过容量的请求返回 429，用来确认容量保护生效；这组数据单独记录，不能把 429 直接算成任务失败。

### 5.5 报告与判定

报告至少包含：

- 提交版本、镜像 tag、测试配置；
- P95（POST、任务端到端、服务端执行）；
- 最大并发（配置值 + Prometheus/in-flight 观测值）；
- 任务失败率；
- 429 数、未完成数；
- 是否建议拆 worker（例如在目标并发下 P95、失败率、429 是否可接受）。

报告建议放在 `docs/loadtest-0.3.0.md` 或 `reports/`；不要包含密钥或真实用户数据。没有实际运行数据之前，不要预先填 P95 数字。

---

## 6. 实施顺序

1. 完成上一轮 CI/merge/tag（若尚未完成）。
2. 新增 Dockerfile、`.dockerignore`、entrypoint、`.gitattributes`。
3. 新增生产 Compose、Caddyfile、非敏感环境示例、secrets 说明。
4. 给 Histogram 补充自定义桶；补指标测试。
5. 新增 Prometheus 配置、规则、Alertmanager 示例。
6. 新增 loadtest Compose、假 LLM、压测脚本。
7. 跑验收；记录压测报告。
8. 全部通过后再 commit、打新版本 tag（建议 `v0.3.0`）。

### 6.1 验收清单

- [ ] `docker build -t agent-harness-api:local .` 成功。
- [ ] 镜像中不含 `.env`、`deploy/secrets`、测试数据；运行用户不是 root。
- [ ] `docker compose -f deploy/compose.prod.yml --env-file deploy/.env config` 成功。
- [ ] API 容器健康检查通过；`/healthz`、`/readyz` 正常。
- [ ] Caddy 证书签发成功；HTTPS 200；HTTP 跳转 HTTPS。
- [ ] 不带 API Key 的业务请求返回 401；带 Key 能提交和轮询任务。
- [ ] Postgres、Weaviate、API、Prometheus、Alertmanager 未发布到公网。
- [ ] Prometheus 的 `up{job="agent-api"}` 为 1；`/metrics` 的认证成功。
- [ ] `promtool check rules`、`amtool check-config` 通过。
- [ ] 告警规则能在 Prometheus/Alertmanager 中看到；接收端已按部署环境配置（如果要做真实通知）。
- [ ] 压测报告包含 P95、最大并发、失败率，且没有真实 LLM/生产数据。
- [ ] `ruff check .`、`mypy src/agent_app`、单元/集成/E2E 测试没有回归。
- [ ] `pyproject.toml` 版本与发布 tag 一致；tag 在 CI 全绿后创建。

---

## 7. 本轮明确不做

- 多 API 副本/`--workers`/Kubernetes；
- 任务硬超时（需要 worker 隔离）；
- 独立 worker 进程；
- Grafana 大盘（可以使用 Prometheus 内置 UI 和查询，后续再加）；
- 日志中心（Loki/ELK）；
- 限流/WAF/CDN；
- 自动数据库备份和恢复演练；
- 云厂商 secret manager/Vault；
- 真实 LLM 的大流量压测。

---

## 8. 新增/修改文件清单

新增：

```text
Dockerfile
.dockerignore
.gitattributes
deploy/docker-entrypoint.sh
deploy/compose.prod.yml
deploy/Caddyfile
deploy/.env.example
deploy/prometheus/prometheus.yml
deploy/prometheus/rules/agent-api.yml
deploy/alertmanager/alertmanager.yml.example
deploy/compose.loadtest.yml
deploy/loadtest/fake_llm.py
deploy/loadtest/.env.loadtest.example
scripts/loadtest_api.py
docs/loadtest-0.3.0.md            # 可选：实际跑完后的报告
```

修改：

```text
src/agent_app/api/observability.py  # 只增加 Histogram buckets
```

不修改：

```text
docker-compose.yml                  # 保留现有本地开发基础设施
API 路由和鉴权逻辑
```

> 备注：`deploy/.env`、`deploy/secrets/*`、`deploy/alertmanager/alertmanager.yml`、`deploy/loadtest/.env.loadtest` 通过 `.gitignore` 排除，不提交。
