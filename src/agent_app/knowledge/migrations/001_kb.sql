-- 知识库：一次上传一行文档。可重复执行。

create table if not exists kb_knowledge_base (
  knowledge_base_id uuid primary key default gen_random_uuid(),
  tenant_id         text not null,
  store_id          text not null,
  name              text not null,
  description       text not null default '',
  status            text not null default 'active'
                    check (status in ('active', 'disabled')),
  created_at        timestamptz not null default now(),
  updated_at        timestamptz not null default now(),
  unique (tenant_id, store_id, name)
);

create table if not exists kb_chunk_rule (
  rule_id            uuid primary key default gen_random_uuid(),
  knowledge_base_id  uuid not null unique references kb_knowledge_base(knowledge_base_id) on delete cascade,
  mode               text not null default 'default'
                     check (mode in ('default', 'custom')),
  chunk_size         integer not null default 500,
  min_chunk_size     integer not null default 100,
  max_chunk_size     integer not null default 1000,
  chunk_overlap      integer not null default 60,
  max_overlap_ratio  numeric(4,3) not null default 0.500,
  separators         jsonb not null default '["\n\n","\n","。","！","？","；",""]',
  heading_levels     jsonb not null default '[2,3]',
  keep_separator     boolean not null default true,
  table_policy       text not null default 'keep'
                     check (table_policy in ('keep', 'split_rows')),
  code_block_policy  text not null default 'keep'
                     check (code_block_policy in ('keep', 'split')),
  trim_whitespace    boolean not null default true,
  updated_by         text not null default '',
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  check (min_chunk_size >= 50),
  check (max_chunk_size <= 4000),
  check (min_chunk_size <= chunk_size),
  check (chunk_size <= max_chunk_size),
  check (chunk_overlap >= 0),
  check (chunk_overlap < chunk_size),
  check (max_overlap_ratio > 0 and max_overlap_ratio <= 0.500),
  check ((chunk_size - chunk_overlap) >= min_chunk_size),
  check (jsonb_typeof(separators) = 'array' and jsonb_array_length(separators) > 0),
  check (jsonb_typeof(heading_levels) = 'array' and jsonb_array_length(heading_levels) > 0)
);

create table if not exists kb_document (
  document_id        uuid primary key default gen_random_uuid(),
  knowledge_base_id  uuid not null references kb_knowledge_base(knowledge_base_id) on delete cascade,
  tenant_id          text not null,
  store_id           text not null,
  title              text not null,
  source_uri         text not null,
  doc_key            text not null default '',
  version_label      text not null default '',
  uploaded_at        timestamptz not null default now(),
  uploaded_by        text not null,
  effective_from     date,
  effective_to       date,
  content_hash       text not null,
  lifecycle_status   text not null default 'active'
                     check (lifecycle_status in ('active', 'disabled', 'deleted')),
  disabled_at        timestamptz,
  disabled_by        text not null default '',
  disabled_reason    text not null default '',
  deleted_at         timestamptz,
  deleted_by         text not null default '',
  deleted_reason     text not null default '',
  metadata           jsonb not null default '{}'::jsonb,
  updated_at         timestamptz not null default now(),
  check (effective_to is null or effective_from is null or effective_to >= effective_from)
);

create table if not exists kb_chunk (
  chunk_id           uuid primary key default gen_random_uuid(),
  knowledge_base_id  uuid not null references kb_knowledge_base(knowledge_base_id) on delete cascade,
  document_id        uuid not null references kb_document(document_id) on delete cascade,
  rule_id            uuid not null references kb_chunk_rule(rule_id),
  rule_snapshot      jsonb not null default '{}'::jsonb,
  tenant_id          text not null,
  store_id           text not null,
  chunk_index        integer not null check (chunk_index >= 1),
  heading            text not null default '',
  heading_path       jsonb not null default '[]'::jsonb,
  content            text not null,
  char_count         integer not null check (char_count > 0),
  token_count        integer check (token_count is null or token_count > 0),
  content_hash       text not null,
  metadata           jsonb not null default '{}'::jsonb,
  vector_status      text not null default 'skipped'
                     check (vector_status in ('pending', 'ready', 'failed', 'skipped')),
  vector_id          text,
  created_at         timestamptz not null default now(),
  unique (document_id, chunk_index)
);

create index if not exists kb_chunk_document_idx
  on kb_chunk (document_id);

create table if not exists kb_ingest_run (
  run_id             uuid primary key default gen_random_uuid(),
  knowledge_base_id  uuid not null references kb_knowledge_base(knowledge_base_id) on delete cascade,
  document_id        uuid references kb_document(document_id) on delete set null,
  rule_id            uuid not null references kb_chunk_rule(rule_id),
  source_uri         text not null default '',
  doc_key            text not null default '',
  version_label      text not null default '',
  uploaded_by        text not null default '',
  status             text not null default 'running'
                     check (status in ('running', 'succeeded', 'failed')),
  chunk_count        integer not null default 0,
  error              text not null default '',
  started_at         timestamptz not null default now(),
  finished_at        timestamptz
);

create index if not exists kb_ingest_run_kb_started_idx
  on kb_ingest_run (knowledge_base_id, started_at desc);
