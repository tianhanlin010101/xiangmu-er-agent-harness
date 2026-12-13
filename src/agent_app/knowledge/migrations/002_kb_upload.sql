-- 把旧的版本/开关模型迁到「一次上传一行」。不删知识库和规则行。

alter table kb_chunk_rule add column if not exists updated_by text not null default '';

alter table kb_document drop constraint if exists kb_document_knowledge_base_id_doc_key_version_key;
alter table kb_document drop constraint if exists kb_document_status_check;
drop index if exists kb_document_kb_status_idx;

alter table kb_document add column if not exists version_label text not null default '';
alter table kb_document add column if not exists uploaded_at timestamptz not null default now();
alter table kb_document add column if not exists uploaded_by text not null default '';
alter table kb_document add column if not exists lifecycle_status text not null default 'active';
alter table kb_document add column if not exists disabled_at timestamptz;
alter table kb_document add column if not exists disabled_by text not null default '';
alter table kb_document add column if not exists disabled_reason text not null default '';
alter table kb_document add column if not exists deleted_at timestamptz;
alter table kb_document add column if not exists deleted_by text not null default '';
alter table kb_document add column if not exists deleted_reason text not null default '';

alter table kb_document drop column if exists version;
alter table kb_document drop column if exists enabled;
alter table kb_document drop column if exists enabled_updated_at;
alter table kb_document drop column if exists enabled_updated_by;
alter table kb_document drop column if exists status;

alter table kb_document alter column doc_key set default '';
alter table kb_document alter column uploaded_by set default '';

alter table kb_document drop constraint if exists kb_document_lifecycle_status_check;
alter table kb_document add constraint kb_document_lifecycle_status_check
  check (lifecycle_status in ('active', 'disabled', 'deleted'));
alter table kb_document drop constraint if exists kb_document_effective_check;
alter table kb_document add constraint kb_document_effective_check
  check (effective_to is null or effective_from is null or effective_to >= effective_from);

create index if not exists kb_document_kb_lifecycle_idx
  on kb_document (knowledge_base_id, lifecycle_status);

alter table kb_chunk add column if not exists rule_snapshot jsonb not null default '{}'::jsonb;

alter table kb_ingest_run add column if not exists source_uri text not null default '';
alter table kb_ingest_run add column if not exists doc_key text not null default '';
alter table kb_ingest_run add column if not exists version_label text not null default '';
alter table kb_ingest_run add column if not exists uploaded_by text not null default '';
update kb_ingest_run set status = 'succeeded' where status = 'skipped';
update kb_ingest_run set status = 'failed' where status = 'needs_review';
alter table kb_ingest_run drop constraint if exists kb_ingest_run_status_check;
alter table kb_ingest_run add constraint kb_ingest_run_status_check
  check (status in ('running', 'succeeded', 'failed'));

alter table kb_chunk_rule alter column separators set default '["\n\n","\n","。","！","？","；",""]';
