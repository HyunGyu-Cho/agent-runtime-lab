CREATE TABLE run_steps (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    run_id UUID NOT NULL REFERENCES runs(id),

    step_number INTEGER NOT NULL,

    action_type TEXT NOT NULL,

    tool_name TEXT,

    arguments JSONB,

    result JSONB,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_step_number
        CHECK (step_number > 0),

    CONSTRAINT chk_action_type
        CHECK (action_type IN ('tool_call', 'finish')),

    CONSTRAINT uq_run_step
        UNIQUE (run_id, step_number)
);