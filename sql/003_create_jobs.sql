CREATE TABLE jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    run_id UUID NOT NULL UNIQUE REFERENCES runs(id),

    status TEXT NOT NULL DEFAULT 'QUEUED',

    worker_id TEXT,

    attempts INTEGER NOT NULL DEFAULT 0,

    max_attempts INTEGER NOT NULL DEFAULT 3,

    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    lease_expires_at TIMESTAMPTZ,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_jobs_status
        CHECK (
            status IN (
                'QUEUED',
                'RUNNING',
                'COMPLETED',
                'FAILED',
                'CANCELLED'
            )
        ),

    CONSTRAINT chk_jobs_attempts
        CHECK (attempts >= 0),

    CONSTRAINT chk_jobs_max_attempts
        CHECK (max_attempts > 0)
);


CREATE INDEX idx_jobs_queued
ON jobs (available_at, created_at)
WHERE status = 'QUEUED';


CREATE INDEX idx_jobs_running_lease
ON jobs (lease_expires_at)
WHERE status = 'RUNNING';