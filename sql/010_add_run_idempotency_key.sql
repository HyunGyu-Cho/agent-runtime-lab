BEGIN;

-- 같은 요청을 다시 보내도 작업을 하나만 만들기 위한 키. 없으면 비어 있다.
ALTER TABLE runs
ADD COLUMN idempotency_key TEXT;

-- 요청자가 비어 있으면 아래 인덱스가 중복을 막지 못한다.
ALTER TABLE runs
ADD CONSTRAINT chk_runs_idempotency_key
CHECK (idempotency_key IS NULL OR requested_by IS NOT NULL);

CREATE UNIQUE INDEX idx_runs_idempotency_key
ON runs (requested_by, idempotency_key)
WHERE idempotency_key IS NOT NULL;

COMMIT;
