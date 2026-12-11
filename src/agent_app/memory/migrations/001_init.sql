-- 用途：建长期记忆两张表。输入：空库即可重复执行（if not exists）。
-- 输出：memory_batch（只追加的归纳稿）+ memory_entry（当前有效条目，按店铺共享）。

-- 每满 10 轮追加一行。summary 是候选 JSON；merged_at 空=还没并进当前态。
-- session_epoch 是进程内世代，避免重启后 round_to 撞车丢掉新批次。
create table if not exists memory_batch (
  id             bigserial   primary key,
  tenant_id      text        not null,
  store_id       text        not null,
  session_id     text        not null,
  session_epoch  text        not null,
  round_from     integer     not null,
  round_to       integer     not null,
  summary        text        not null,
  merged_at      timestamptz,
  created_at     timestamptz not null default now(),
  unique (tenant_id, store_id, session_id, session_epoch, round_to)
);

-- 当前态：superseded_at 为空才召回。更新=先作废旧行再插新行。
create table if not exists memory_entry (
  id             bigserial   primary key,
  tenant_id      text        not null,
  store_id       text        not null,
  mem_key        text        not null,
  kind           text        not null
                             check (kind in ('rule','preference','persona','fact')),
  value          text        not null,
  confidence     real        not null default 0.8,
  updated_at     timestamptz not null,
  superseded_at  timestamptz,
  source_session text        not null,
  source_batch   bigint      references memory_batch(id)
);

create unique index if not exists memory_entry_current_uniq
  on memory_entry (tenant_id, store_id, mem_key)
  where superseded_at is null;

create index if not exists memory_entry_recall_idx
  on memory_entry (tenant_id, store_id, kind, updated_at desc)
  where superseded_at is null;
