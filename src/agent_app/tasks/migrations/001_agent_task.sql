create table if not exists agent_task (
  task_id          text primary key,
  session_id       text not null,
  tenant_id        text not null,
  store_id         text not null,
  thread_id        text not null unique,
  status           text not null
                   check (status in ('running','waiting','completed','cancelled','failed')),
  question         text not null,
  answer           text,
  interrupt_payload jsonb,
  error            text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  completed_at     timestamptz
);

create index if not exists agent_task_session_idx
  on agent_task (tenant_id, store_id, session_id, created_at desc);

create index if not exists agent_task_status_idx
  on agent_task (status, updated_at desc);
