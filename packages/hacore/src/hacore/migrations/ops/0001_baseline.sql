-- Baseline of the database ops (ADR 101): runs and cursors of the built-in worker
-- (ADR 050), as the worker created them on its first start until 0.11.0. Idempotent, so
-- existing databases pass it without a change. The objects belong to the ops role, which
-- reads and writes them; SET LOCAL ends with this migration's transaction.
SET LOCAL ROLE ${ops_user};
CREATE SCHEMA IF NOT EXISTS worker;
CREATE TABLE IF NOT EXISTS worker.job_run (
    run_id      bigserial PRIMARY KEY,
    job         text NOT NULL,
    trigger     text NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status      text NOT NULL CHECK (status IN ('running', 'success', 'failure')),
    error       text,
    result      jsonb
);
CREATE INDEX IF NOT EXISTS job_run_job_started ON worker.job_run (job, started_at DESC);
CREATE TABLE IF NOT EXISTS worker.cursor (
    name       text PRIMARY KEY,
    value      text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
