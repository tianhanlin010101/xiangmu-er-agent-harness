# knowledge/：语料与切片入库

一次上传 = 一个 `document_id` + 一组切片。系统只负责解析、切块、原子写入，并记下上传人、上传时间和有效期。

文档之间什么关系、用哪一篇、何时停用或删除，全部由人决定。系统不比较版本、不去重、不自动废弃。

## 语料

```text
knowledge/
└── refund-policy.md              # 模拟退款政策
tests/fixtures/kb_questions.json  # 配套问题集
tests/fixtures/long_policy.md     # 长文档切块样例
```

`refund-policy.md` 仅用于学习和测试，不代表真实业务承诺。

```powershell
.\.venv\Scripts\python.exe -m pytest tests\test_kb_step0.py -q
```

## 上传

需要 PostgreSQL，`.env` 里填写 `POSTGRES_DSN`。脚本自己建表，不改图、不进 Deps。

```powershell
.\.venv\Scripts\python.exe scripts\init_kb.py --tenant demo --store store-1 --name 退款政策

.\.venv\Scripts\python.exe scripts\init_kb.py --tenant demo --store store-1 --name 退款政策 --rule-mode custom --chunk-size 400

.\.venv\Scripts\python.exe scripts\update_kb_rule.py --kb-id <知识库UUID> --by alice --chunk-size 600

.\.venv\Scripts\python.exe scripts\ingest_kb.py --kb-id <知识库UUID> --file knowledge\refund-policy.md --by alice --dry-run

.\.venv\Scripts\python.exe scripts\ingest_kb.py --kb-id <知识库UUID> --file knowledge\refund-policy.md --by alice

.\.venv\Scripts\python.exe scripts\ingest_kb.py --kb-id <知识库UUID> --path knowledge\ --by alice --effective-from 2026-01-01
```

`--by` 必填。同一文件上传两次会得到两行文档、两组切片。失败只写 `failed` 运行记录，不写文档、不改旧数据。改完文件或规则后重新上传。

退出码：`0` 全部成功/dry-run；`1` 配置错误；`2` 数据库不可用；`3` 有文档上传失败。

每个知识库只有一条切块规则。上传只读这条规则，不能指定 `--rule-id`。改规则用 `update_kb_rule.py`，不会自动重切旧文档。

默认切块：目标 500、最小 100、最大 1000、重叠 60。文字按句子贪心合并，同节可重叠；`table_policy=keep` 时整表超过最大块会失败，不截断。

## 人工管理

```powershell
.\.venv\Scripts\python.exe scripts\list_kb_documents.py --kb-id <知识库UUID>
.\.venv\Scripts\python.exe scripts\list_kb_documents.py --kb-id <知识库UUID> --status active

.\.venv\Scripts\python.exe scripts\set_document_lifecycle.py --document-id <文档UUID> --status disabled --by alice --reason 口径待审
.\.venv\Scripts\python.exe scripts\set_document_lifecycle.py --document-id <文档UUID> --status active --by alice

.\.venv\Scripts\python.exe scripts\set_document_validity.py --document-id <文档UUID> --by alice --effective-from 2026-01-01 --effective-to 2026-12-31

# 物理删除（默认软删即可；这个会真删行）
.\.venv\Scripts\python.exe scripts\purge_kb_document.py --document-id <文档UUID> --by alice --yes
```

`lifecycle_status`：active / disabled / deleted。过期只影响以后检索，系统不改生命周期、不删数据。停用或过期不会删 Weaviate 对象；物理删除才会先清向量再删 PG。

以后检索应同时满足：`lifecycle_status=active`，且今天在有效期内。同一标签多篇 active 时系统不挑。

## 向量索引

上传事务只写 `pending` 或 `skipped`，不调 embedding。默认 `EMBEDDING_ENABLED=false`，切片为 `skipped`。打开开关后上传为 `pending`，再单独建索引。

先自检模型（key、模型名、1024 维）：

```powershell
.\.venv\Scripts\python.exe scripts\check_embedding.py
```

```powershell
.\.venv\Scripts\python.exe scripts\index_kb_chunks.py --kb-id <知识库UUID> --stats

.\.venv\Scripts\python.exe scripts\index_kb_chunks.py --kb-id <知识库UUID>

.\.venv\Scripts\python.exe scripts\index_kb_chunks.py --document-id <文档UUID>
```

`--reindex` 把 `ready` 打回 `pending`；`--retry-failed` 把可恢复的 `failed` 打回 `pending`（超过 embedding 输入上限的永久失败除外）。集合名 `KbChunk_v1_1024`，对象 UUID = `chunk_id`。

退出码：`0` 成功；`1` 配置错误；`2` 数据库或 Weaviate 不可用；`3` 部分失败。

## 怎么加新文档

1. 在 `knowledge/` 放 Markdown；
2. frontmatter 至少要能得到标题（`title` 或一级标题）；`doc_key` / `version_label` 可选，只是标签；
3. 有效期可写在 frontmatter，命令行优先；
4. `--dry-run` 看切片，再正式上传。
