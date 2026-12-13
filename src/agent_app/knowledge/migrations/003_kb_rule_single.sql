-- 一库一行规则。可重复执行。

alter table kb_chunk_rule add column if not exists mode text not null default 'default';

do $$
begin
  if exists (
    select 1 from information_schema.columns
    where table_schema = 'public' and table_name = 'kb_chunk_rule' and column_name = 'is_current'
  ) then
    create temporary table kb_rule_keep on commit drop as
    select distinct on (knowledge_base_id) rule_id, knowledge_base_id
    from kb_chunk_rule
    order by knowledge_base_id, is_current desc, version desc, created_at desc;

    update kb_chunk c
    set rule_id = k.rule_id
    from kb_rule_keep k
    where c.knowledge_base_id = k.knowledge_base_id
      and c.rule_id is distinct from k.rule_id;

    update kb_ingest_run r
    set rule_id = k.rule_id
    from kb_rule_keep k
    where r.knowledge_base_id = k.knowledge_base_id
      and r.rule_id is distinct from k.rule_id;

    delete from kb_chunk_rule r
    where not exists (select 1 from kb_rule_keep k where k.rule_id = r.rule_id);
  end if;
end $$;

insert into kb_chunk_rule (knowledge_base_id, mode)
select kb.knowledge_base_id, 'default'
from kb_knowledge_base kb
where not exists (
  select 1 from kb_chunk_rule r where r.knowledge_base_id = kb.knowledge_base_id
);

drop index if exists kb_chunk_rule_current_uniq;
alter table kb_chunk_rule drop constraint if exists kb_chunk_rule_knowledge_base_id_version_key;

alter table kb_chunk_rule drop column if exists version;
alter table kb_chunk_rule drop column if exists is_current;
alter table kb_chunk_rule drop column if exists name;
alter table kb_chunk_rule drop column if exists splitter;
alter table kb_chunk_rule drop column if exists length_unit;

alter table kb_chunk_rule drop constraint if exists kb_chunk_rule_mode_check;
alter table kb_chunk_rule add constraint kb_chunk_rule_mode_check
  check (mode in ('default', 'custom'));

create unique index if not exists kb_chunk_rule_kb_uniq
  on kb_chunk_rule (knowledge_base_id);
