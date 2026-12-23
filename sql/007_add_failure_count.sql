BEGIN;

ALTER TABLE jobs
ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0;

ALTER TABLE jobs
ADD CONSTRAINT chk_jobs_failure_count
CHECK (failure_count >= 0);

COMMIT;