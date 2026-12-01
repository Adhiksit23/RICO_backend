BEGIN;

CREATE TABLE IF NOT EXISTS rico.predict_monitor_job (
    id_job BIGSERIAL PRIMARY KEY,
    id_part TEXT NOT NULL,
    id_die TEXT,
    trigger TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 5,
    last_error TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    claimed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_predict_monitor_job_active
ON rico.predict_monitor_job (id_part)
WHERE status IN ('PENDING', 'RUNNING');

CREATE INDEX IF NOT EXISTS idx_predict_monitor_job_pending
ON rico.predict_monitor_job (status, next_attempt_at, created_at);

COMMIT;
