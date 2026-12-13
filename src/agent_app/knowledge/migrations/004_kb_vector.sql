-- 向量索引队列。可重复执行。

alter table kb_chunk
  add column if not exists embed_attempts    integer not null default 0,
  add column if not exists last_error        text not null default '',
  add column if not exists next_attempt_at   timestamptz,
  add column if not exists embedded_at       timestamptz,
  add column if not exists vector_updated_at timestamptz;

do $$
begin
  if exists (
    select 1 from pg_constraint where conname = 'kb_chunk_vector_status_check'
  ) then
    alter table kb_chunk drop constraint kb_chunk_vector_status_check;
  end if;
  alter table kb_chunk add constraint kb_chunk_vector_status_check
    check (vector_status in ('pending', 'indexing', 'ready', 'failed', 'skipped'));
end $$;

create index if not exists kb_chunk_vector_queue_idx
  on kb_chunk (vector_status, next_attempt_at);
