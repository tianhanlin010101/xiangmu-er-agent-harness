# knowledge/：语料与切片入库

一次上传 = 一个 `document_id` + 一组切片。系统只负责解析、切块、原子写入，并记下上传人、上传时间和有效期。

文档之间什么关系、用哪一篇、何时停用或删除，全部由人决定。系统不比较版本、不去重、不自动废弃。

## 语料

```text
knowledge/
├── refund-policy.md              # 模拟退款政策
└── fts_dict.txt                  # 全文检索自定义词典（可选）
tests/fixtures/kb_questions.json  # 配套问题集
tests/fixtures/kb_eval.json       # 检索评测（14 条正例 + 10 条负例）
tests/fixtures/long_policy.md     # 长文档切块样例
tests/fixtures/fts_policy.md      # 全文检索 heading 样例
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

.\.venv\Scripts\python.exe scripts\ingest_kb.py --kb-id <知识库UUID> --file knowledge\refund-policy.md --by alice --no-index
```

`--by` 必填。同一文件上传两次会得到两行文档、两组切片。失败只写 `failed` 运行记录，不写文档、不改旧数据。改完文件或规则后重新上传。

默认上传成功后自动回填全文索引；`EMBEDDING_ENABLED=true` 时再建向量。索引失败只警告，不改上传退出码。`--no-index` 跳过这一步，事后再跑 `index_fts.py` / `index_kb_chunks.py`。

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

## 全文索引

关键词检索走 PostgreSQL `tsvector`，和向量索引分开。`ingest_kb.py` 默认会回填分词；`--no-index` 时新切片 `content_tokens` 为空，需要单独回填。不看 `vector_status`，`skipped` 也会建关键词索引。

```powershell
.\.venv\Scripts\python.exe scripts\index_fts.py --stats

.\.venv\Scripts\python.exe scripts\index_fts.py --kb-id <知识库UUID>

.\.venv\Scripts\python.exe scripts\index_fts.py --document-id <文档UUID>

.\.venv\Scripts\python.exe scripts\search_fts.py --query 退款时效 --kb-id <知识库UUID>
```

`--reindex` 把范围内的 `tokenizer_version` 置空后重算。默认查询是 OR；`--mode and` 要求词都出现。换 jieba 版本或改 `knowledge/fts_dict.txt` 后需要全量重算。

## 检索

`.env` 填写 `KB_IDS`（逗号分隔知识库 UUID）后，对话会多一个 `kb_search` 工具。不填则行为不变。手工对比三种模式：

```powershell
.\.venv\Scripts\python.exe scripts\search_kb.py --query 退款多久到账 --kb-id <知识库UUID>
.\.venv\Scripts\python.exe scripts\search_kb.py --query 退款多久到账 --kb-id <知识库UUID> --w-vec 1 --w-fts 1
```

默认融合权重是向量 0.5 / 关键词 0.5（`.env` 里 `RRF_VECTOR_WEIGHT` / `RRF_FTS_WEIGHT`）。调权重以评测表为准。

融合前丢掉向量分低于 `KB_MIN_VECTOR_SCORE`（默认 0.6）的命中；填 `0` 关闭。低于门槛的向量命中不会再被全文检索救回。

## 评测

`tests/fixtures/kb_eval.json` 共 14 条可回答问题 + 10 条负例。期望章节来自 `refund-policy.md` 真实标题（编号写不写都能匹配）。`recall@k` / MRR 只算正例；负例看 `neg_max_vec`（原始向量分）。未命中仍退出 0，除非 `--strict`。

```powershell
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode fts
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode vector
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode hybrid --w-vec 1 --w-fts 1
.\.venv\Scripts\python.exe scripts\eval_retrieval.py --mode hybrid
```

当前库（退款政策，24 切片，k=5；正例 14 / 负例 10；`KB_MIN_VECTOR_SCORE=0.6`）：

| 模式 | recall@5 | MRR | neg_max_vec |
| --- | --- | --- | --- |
| 混合 0.5 / 0.5（默认） | 13/14 = 0.93 | 0.84 | 0.00（无命中） |

原 12 条正例仍全中。新增「七天无理由从哪天开始算」向量分 0.55–0.59，低于 0.6，被门槛丢掉；不降到 0.55，否则「换货可以换几次」(0.60) 等负例会进来。

## 怎么加新文档

1. 在 `knowledge/` 放 Markdown；
2. frontmatter 至少要能得到标题（`title` 或一级标题）；`doc_key` / `version_label` 可选，只是标签；
3. 有效期可写在 frontmatter，命令行优先；
4. `--dry-run` 看切片，再正式上传。
