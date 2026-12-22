CREATE TABLE runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    service TEXT NOT NULL,

    status TEXT NOT NULL DEFAULT 'QUEUED',

    context JSONB NOT NULL DEFAULT '{}',

    current_step INTEGER NOT NULL DEFAULT 0,

    used_tokens INTEGER NOT NULL DEFAULT 0,

    result TEXT,

    error_message TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_runs_status
        CHECK (
            status IN (
                'QUEUED',
                'RUNNING',
                'COMPLETED',
                'FAILED',
                'CANCELLED'
            )
        ),

    CONSTRAINT chk_runs_current_step
        CHECK (current_step >= 0),

    CONSTRAINT chk_runs_used_tokens
        CHECK (used_tokens >= 0)
);