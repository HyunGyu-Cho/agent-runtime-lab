CREATE TABLE approvals (

    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    run_id UUID NOT NULL REFERENCES runs(id),

    step_number INTEGER NOT NULL,

    tool_name TEXT NOT NULL,

    arguments JSONB NOT NULL,

    idempotency_key TEXT NOT NULL UNIQUE,

    status TEXT NOT NULL DEFAULT 'PENDING',

    requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    decided_at TIMESTAMPTZ,

    decided_by TEXT,

    rejection_reason TEXT,

    CONSTRAINT chk_approval_status
        CHECK (
            status IN (
                'PENDING',
                'APPROVED',
                'REJECTED'
            )
        ),

    CONSTRAINT chk_approval_step
        CHECK (step_number > 0),

    CONSTRAINT uq_approval_run_step
        UNIQUE (run_id, step_number)
);


CREATE INDEX idx_approvals_pending
ON approvals (requested_at)
WHERE status = 'PENDING';