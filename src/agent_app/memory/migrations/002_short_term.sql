-- 用途：短期轮次全量落库。读取窗口是「最新 N 轮」视图，不在库内截断。
create table if not exists memory_turn (
  id          bigserial primary key,
  tenant_id   text not null,
  store_id    text not null,
  session_id  text not null,
  turn_index  integer not null,
  human       text not null,
  ai          text not null,
  created_at  timestamptz not null default now(),
  unique (tenant_id, store_id, session_id, turn_index)
);

create index if not exists memory_turn_recent_idx
  on memory_turn (tenant_id, store_id, session_id, turn_index desc);
