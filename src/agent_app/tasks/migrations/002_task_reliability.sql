ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS owner text NOT NULL DEFAULT '';
ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz;
ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz;
ALTER TABLE agent_task ADD COLUMN IF NOT EXISTS waiting_expires_at timestamptz;

ALTER TABLE agent_task DROP CONSTRAINT IF EXISTS agent_task_status_check;
ALTER TABLE agent_task ADD CONSTRAINT agent_task_status_check
  CHECK (status IN ('running','waiting','completed','cancelled','failed','expired'));

CREATE INDEX IF NOT EXISTS agent_task_lease_idx
  ON agent_task (lease_expires_at)
  WHERE status = 'running' AND lease_expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS agent_task_waiting_exp_idx
  ON agent_task (waiting_expires_at)
  WHERE status = 'waiting' AND waiting_expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS agent_task_session_created_idx
  ON agent_task (tenant_id, store_id, session_id, created_at DESC, task_id DESC);

CREATE TABLE IF NOT EXISTS agent_task_idempotency (
  tenant_id text NOT NULL,
  store_id text NOT NULL,
  operator_id text NOT NULL,
  endpoint text NOT NULL,
  idem_key text NOT NULL,
  request_hash text NOT NULL,
  task_id text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id, store_id, operator_id, endpoint, idem_key)
);

CREATE INDEX IF NOT EXISTS agent_task_idempotency_expires_idx
  ON agent_task_idempotency (expires_at);
