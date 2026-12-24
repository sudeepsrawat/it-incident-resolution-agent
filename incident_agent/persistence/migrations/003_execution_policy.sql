-- v2: approvals bound to an immutable plan hash, durable idempotent executions.

ALTER TABLE approvals ADD COLUMN IF NOT EXISTS plan_hash        TEXT;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS status           TEXT NOT NULL DEFAULT 'pending';
-- pending | approved | partial | rejected | auto_approved | superseded | consumed
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS approved_indices JSONB;
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS consumed_at      TIMESTAMPTZ;
UPDATE approvals SET status = CASE WHEN decision IS NULL THEN 'pending' ELSE 'consumed' END
WHERE plan_hash IS NULL AND status = 'pending' AND decision IS NOT NULL;

ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS execution_id TEXT;
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS approval_id  BIGINT REFERENCES approvals(id);
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS action_index INT;
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS updated_at   TIMESTAMPTZ NOT NULL DEFAULT now();
-- status: started | succeeded | failed | unknown
CREATE UNIQUE INDEX IF NOT EXISTS remediation_actions_execution_uq
    ON remediation_actions (execution_id) WHERE execution_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS remediation_actions_incident_idx ON remediation_actions (incident_id);
