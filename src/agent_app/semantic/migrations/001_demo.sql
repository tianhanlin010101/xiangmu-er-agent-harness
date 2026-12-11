create schema if not exists semantic_demo;

create table if not exists semantic_demo.order_item_fact (
  tenant_id        text not null,
  store_id         text not null,
  order_id         text not null,
  item_id          text not null,
  order_status     text not null,
  created_at       timestamptz not null,
  paid_at          timestamptz,
  shipped_at       timestamptz,
  signed_at        timestamptz,
  confirmed_at     timestamptz,
  cash_received_at timestamptz,
  item_amount      numeric(12,2) not null,
  refund_amount    numeric(12,2) not null default 0,
  shipping_fee     numeric(12,2) not null default 0,
  tax_amount       numeric(12,2) not null default 0,
  channel          text not null,
  category         text not null,
  sku              text not null,
  primary key (tenant_id, store_id, order_id, item_id)
);

create index if not exists order_item_fact_time_idx
  on semantic_demo.order_item_fact (tenant_id, store_id, created_at);
