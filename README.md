# 电商运营智能体

给运营人员一条只读闭环：**查数 → 给结论 → 出动作建议**。本阶段不改价、不退款、不发券。

默认智能体是 `ops`。订单、库存、报表、平台规则走工具；`calculator` / `now` 仍留给 `react` 做冒烟。

## 安装

需要 Python 3.11 或更高版本。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -e .
Copy-Item .env.example .env
```

在 `.env` 填入 `LLM_API_KEY`。没有 `DB_DSN` 时使用内置演示库（租户 `demo`，店铺 `store-1`）。

## 运行

```powershell
.\.venv\Scripts\python.exe -m agent_app "订单 20261209001 为什么还没发货"
.\.venv\Scripts\python.exe -m agent_app --role 客服 "SKU-A01 还有货吗"
.\.venv\Scripts\python.exe -m agent_app --verbose --session s1 "哪些 SKU 快断货了"
.\.venv\Scripts\python.exe -m agent_app --interactive --role 运营
```

常用参数：`--tenant`、`--store`、`--operator`、`--role`（客服 / 运营 / 管理员）、`--session`。同一 `--session` 多轮可引用上一轮结论。

客服只能查订单和政策；运营可查库存和报表。无权工具不会出现在模型可调用列表里，硬编工具名也会被拒绝。

## 验证

```powershell
.\.venv\Scripts\python.exe scripts\smoke.py
```

离线冒烟覆盖：工具循环、越权、截断、脱敏、注入包裹、会话记忆、限额。

在线评测（会调用真实模型）：

```powershell
.\.venv\Scripts\python.exe evals\run.py --limit 5
```

## 扩展

新增一种智能体时，注册时声明工具组即可，不必改 `container.py`：

```python
@AgentFactory.register("planner", toolsets=("report", "sku"))
def build_planner(deps):
    ...
```
