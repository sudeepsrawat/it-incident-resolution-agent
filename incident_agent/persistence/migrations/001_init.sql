-- Incident history, agent trace, approvals, actions, knowledge base and eval results.
-- LangGraph checkpoint tables are created separately by AsyncPostgresSaver.setup().

CREATE TABLE IF NOT EXISTS incidents (
    id                  UUID PRIMARY KEY,
    thread_id           TEXT NOT NULL UNIQUE,
    environment_id      TEXT NOT NULL,
    title               TEXT NOT NULL,
    service             TEXT,
    severity            TEXT,
    alert               JSONB NOT NULL,
    status              TEXT NOT NULL DEFAULT 'open',
    triage              JSONB,
    findings            JSONB,
    root_cause_category TEXT,
    root_cause          TEXT,
    confidence          REAL,
    remediation_plan    JSONB,
    verification        JSONB,
    report_md           TEXT,
    metrics             JSONB,
    error               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at         TIMESTAMPTZ,
    search_tsv          TSVECTOR GENERATED ALWAYS AS (
        to_tsvector('english', coalesce(title, '') || ' ' || coalesce(root_cause, '') || ' ' ||
                               coalesce(root_cause_category, '') || ' ' || coalesce(report_md, ''))
    ) STORED
);
CREATE INDEX IF NOT EXISTS incidents_status_idx ON incidents (status);
CREATE INDEX IF NOT EXISTS incidents_created_idx ON incidents (created_at DESC);
CREATE INDEX IF NOT EXISTS incidents_search_idx ON incidents USING GIN (search_tsv);

CREATE TABLE IF NOT EXISTS incident_events (
    id          BIGSERIAL PRIMARY KEY,
    incident_id UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    node        TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS incident_events_incident_idx ON incident_events (incident_id, id);

CREATE TABLE IF NOT EXISTS approvals (
    id                BIGSERIAL PRIMARY KEY,
    incident_id       UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    requested_actions JSONB NOT NULL,
    decision          TEXT,            -- NULL while pending, then approved | rejected | partial
    approved_actions  JSONB,
    approver          TEXT,
    comment           TEXT,
    requested_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS approvals_incident_idx ON approvals (incident_id);

CREATE TABLE IF NOT EXISTS remediation_actions (
    id             BIGSERIAL PRIMARY KEY,
    incident_id    UUID REFERENCES incidents(id) ON DELETE CASCADE,
    environment_id TEXT NOT NULL,
    action         TEXT NOT NULL,
    params         JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk           TEXT NOT NULL,
    status         TEXT NOT NULL,    -- succeeded | failed | skipped
    result         JSONB,
    executed_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS remediation_actions_env_idx ON remediation_actions (environment_id);

CREATE TABLE IF NOT EXISTS runbook_chunks (
    id        BIGSERIAL PRIMARY KEY,
    doc_id    TEXT NOT NULL,
    title     TEXT NOT NULL,
    section   TEXT NOT NULL,
    content   TEXT NOT NULL,
    embedding REAL[] NOT NULL,
    tsv       TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', title || ' ' || section || ' ' || content)) STORED,
    UNIQUE (doc_id, section)
);
CREATE INDEX IF NOT EXISTS runbook_chunks_tsv_idx ON runbook_chunks USING GIN (tsv);

CREATE TABLE IF NOT EXISTS eval_runs (
    id         UUID PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    config     JSONB NOT NULL,
    summary    JSONB
);

CREATE TABLE IF NOT EXISTS eval_results (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID NOT NULL REFERENCES eval_runs(id) ON DELETE CASCADE,
    scenario_id TEXT NOT NULL,
    incident_id UUID,
    result      JSONB NOT NULL
);
