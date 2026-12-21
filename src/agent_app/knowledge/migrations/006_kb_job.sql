-- 知识库异步任务队列（与 kb_ingest_run 审计表分离）。可重复执行。

create table if not exists kb_job (
  job_id             uuid primary key default gen_random_uuid(),
  job_type           text not null
                     check (job_type in ('ingest', 'index')),
  knowledge_base_id  uuid references kb_knowledge_base(knowledge_base_id) on delete set null,
  payload            jsonb not null default '{}'::jsonb,
  status             text not null default 'pending'
                     check (status in ('pending', 'running', 'succeeded', 'failed')),
  attempts           integer not null default 0,
  max_attempts       integer not null default 3,
  owner              text not null default '',
  lease_expires_at   timestamptz,
  error              text not null default '',
  created_by         text not null default '',
  created_at         timestamptz not null default now(),
  started_at         timestamptz,
  finished_at        timestamptz,
  check (attempts >= 0),
  check (max_attempts >= 1),
  check (jsonb_typeof(payload) = 'object')
);

create index if not exists kb_job_pending_idx
  on kb_job (created_at, job_id)
  where status = 'pending';

create index if not exists kb_job_kb_status_idx
  on kb_job (knowledge_base_id, status, created_at desc);

create index if not exists kb_job_lease_idx
  on kb_job (lease_expires_at)
  where status = 'running' and lease_expires_at is not null;

-- ingest 必须绑定知识库；清掉历史无效行后再加约束（可重复执行）。
delete from kb_job
 where job_type = 'ingest' and knowledge_base_id is null;

alter table kb_job drop constraint if exists kb_job_ingest_requires_kb;
alter table kb_job add constraint kb_job_ingest_requires_kb
  check ((job_type <> 'ingest') or (knowledge_base_id is not null));
