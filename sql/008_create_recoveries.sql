-- 승인받은 재실행 기록. 도구가 다시 실행돼도 작업은 한 번만 되살린다.
CREATE TABLE recoveries (
    idempotency_key TEXT PRIMARY KEY,

    run_ids UUID[] NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_recoveries_run_ids
        CHECK (cardinality(run_ids) > 0)
);
