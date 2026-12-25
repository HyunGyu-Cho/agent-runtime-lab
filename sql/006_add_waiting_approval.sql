BEGIN;

-- runs 기존 상태 제약조건 제거
ALTER TABLE runs
DROP CONSTRAINT chk_runs_status;

-- runs 새로운 상태 제약조건 추가
ALTER TABLE runs
ADD CONSTRAINT chk_runs_status
CHECK (
    status IN (
        'QUEUED',
        'RUNNING',
        'WAITING_APPROVAL',
        'COMPLETED',
        'FAILED',
        'CANCELLED'
    )
);

-- jobs 기존 상태 제약조건 제거
ALTER TABLE jobs
DROP CONSTRAINT chk_jobs_status;

-- jobs 새로운 상태 제약조건 추가
ALTER TABLE jobs
ADD CONSTRAINT chk_jobs_status
CHECK (
    status IN (
        'QUEUED',
        'RUNNING',
        'WAITING_APPROVAL',
        'COMPLETED',
        'FAILED',
        'CANCELLED'
    )
);

COMMIT;