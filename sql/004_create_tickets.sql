CREATE TABLE tickets (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    idempotency_key TEXT NOT NULL UNIQUE,

    title TEXT NOT NULL,

    team TEXT NOT NULL,

    priority TEXT NOT NULL,

    status TEXT NOT NULL DEFAULT 'OPEN',

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);