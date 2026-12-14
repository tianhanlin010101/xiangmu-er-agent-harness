-- 全文索引。必须用 to_tsvector('simple', ...)，单参数版本不能做生成列。

alter table kb_chunk
  add column if not exists content_tokens    text not null default '',
  add column if not exists tokenizer_version text not null default '',
  add column if not exists fts tsvector
    generated always as (to_tsvector('simple', content_tokens)) stored;

create index if not exists kb_chunk_fts_idx
  on kb_chunk using gin (fts);
