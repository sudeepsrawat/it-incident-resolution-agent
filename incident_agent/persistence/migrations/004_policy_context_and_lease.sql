-- v2.1: evidence context stored with each approval (re-checked at execution) and execution leases.
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS context JSONB;
ALTER TABLE remediation_actions ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;
