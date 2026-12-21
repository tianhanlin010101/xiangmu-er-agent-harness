# Postgres 备份与恢复（D5 最小版）

> 适用范围：当前项目的本地/演示环境；本轮只实现备份脚本和恢复演练，不实现定时任务、异地存储和自动告警。
>
> 默认目标：`agent-prod-postgres-1` 容器里的 `agent_memory` 数据库；脚本可通过 `PG_CONTAINER`、`PG_USER`、`PG_DATABASE` 覆盖。
>
> 运行脚本的终端需要能访问 Docker CLI；当前环境请在 WSL 中执行。

## 覆盖范围

备份使用 `pg_dump --format=custom`，备份整个 `agent_memory` 数据库，包含：

- `public.agent_task`
- `public.agent_task_idempotency`
- `public.memory_turn`
- `public.memory_entry`
- `public.memory_batch`
- `langgraph.checkpoints`
- `langgraph.checkpoint_writes`
- `langgraph.checkpoint_blobs`
- `langgraph.checkpoint_migrations`

同时包含这些表的索引、约束、序列和 schema。**不包含** Weaviate 向量数据、模型/外部服务状态，以及 `deploy/secrets` 中的密钥；如果启用向量检索，需要另行备份 Weaviate。

## 最小策略

- **备份方式**：从运行中的 Postgres 容器执行逻辑备份，生成自定义格式 `.dump`。
- **保存位置**：默认 `backups/postgres/`，在数据库数据卷之外；该目录已加入 `.gitignore`。
- **文件校验**：备份完成前先用 `pg_restore --list` 验证可读，并生成 `.sha256` 校验文件。
- **权限与敏感数据**：备份包含任务问题/回答和记忆数据，脚本将目录设为 700、文件设为 600；不要提交到 Git，不要发到不受控位置。生产环境应加密或使用受控存储。
- **保留策略**：默认保留最近 7 份，可用 `KEEP=0` 保留全部；不自动删除 `backups/` 之外的任何文件。
- **RPO/RTO**：本最小版是手工备份，RPO 取决于上次备份时间，没有保障；恢复演练实测 RTO 见下表。它不是生产 SLA，生产化需要定时备份、异地副本和定期演练。
- **恢复演练**：只恢复到临时数据库 `agent_restore_drill`，验证行数与源库一致后自动删除；不会覆盖 `agent_memory`。默认要求演练库以 `agent_restore_drill` 开头，且禁止指向源库。

## 使用命令

在 WSL 中，从项目根目录执行；先确认目标 Postgres 容器正在运行（例如 `docker ps` 能看到 `agent-prod-postgres-1`）：

```sh
sh scripts/backup_postgres.sh
sh scripts/restore_postgres_drill.sh backups/postgres/<file>.dump
```

Windows PowerShell 中也可以：

```powershell
wsl sh scripts/backup_postgres.sh
wsl sh scripts/restore_postgres_drill.sh backups/postgres/<file>.dump
```

常用环境变量：

```text
PG_CONTAINER=agent-prod-postgres-1
PG_USER=agent
PG_DATABASE=agent_memory
BACKUP_DIR=backups/postgres
KEEP=7
DRILL_DB=agent_restore_drill
KEEP_DRILL_DB=0   # 设为 1 时保留演练库，便于人工检查
```

演练脚本会创建临时库、恢复备份、逐表比较 `agent_task`、幂等表、memory 表和 checkpoint 表的行数，然后删除临时库。需要保留演练库检查时设置 `KEEP_DRILL_DB=1`。

## 本次本地演练记录

- 备份文件：`backups/postgres/agent_memory_20261218T151457Z.dump`
- 备份大小：`21631` bytes
- SHA256：`3bc4bee8758737b77d8163991af5a29c8359d8c311d9e5416deeb19d6bb60e95`
- 恢复耗时：约 `3` 秒（数据库恢复到临时库的耗时，不含 API/外层服务启动时间）
- 演练目标：`agent_restore_drill`（结束后已删除）
- 结果：校验通过，所有检查表行数一致

| 表 | 源库行数 | 恢复库行数 |
|---|---:|---:|
| `public.agent_task` | 1 | 1 |
| `public.agent_task_idempotency` | 1 | 1 |
| `public.memory_turn` | 1 | 1 |
| `public.memory_entry` | 0 | 0 |
| `public.memory_batch` | 0 | 0 |
| `langgraph.checkpoints` | 0 | 0 |
| `langgraph.checkpoint_writes` | 0 | 0 |
| `langgraph.checkpoint_blobs` | 0 | 0 |
| `langgraph.checkpoint_migrations` | 10 | 10 |

说明：当时本地测试库里没有 waiting/中断任务，所以 `checkpoints`、`checkpoint_writes`、`checkpoint_blobs` 都是 0 行；这些表的结构和行数都已完成恢复校验，但本次演练没有验证“带 checkpoint 的 waiting 任务恢复续跑”。这个场景仍需在真实产生 waiting 任务后再做一次。

## 后续（本轮未做）

- 定时自动备份（cron/systemd timer）和备份失败告警；
- 异地/独立磁盘保存、加密与权限管理；
- 生产库恢复前的 API 停写和恢复后 API smoke；
- Weaviate/向量数据单独备份；
- 用真实 waiting 任务验证 checkpoint 恢复续跑。

本轮只做最小可运行链路，以上项目作为后续生产化事项。
