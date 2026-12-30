-- 요청한 사람. API를 거치지 않았거나 이전에 만든 작업은 비어 있다.
ALTER TABLE runs
ADD COLUMN requested_by TEXT;
