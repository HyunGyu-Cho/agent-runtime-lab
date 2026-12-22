import json

from psycopg.rows import dict_row

from app.database import get_connection
from app.state_machine import validate_transition


# Worker가 실행할 Job 획득
def claim_job(worker_id: str) -> dict | None:

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 1. 실행 가능한 Job 조회 및 Lock 획득
            cursor.execute(
                """
                SELECT j.*
                FROM jobs j
                JOIN runs r ON j.run_id = r.id
                WHERE j.status = 'QUEUED'
                  AND r.status = 'QUEUED'
                  AND j.available_at <= NOW()
                  AND j.attempts < j.max_attempts
                ORDER BY j.available_at, j.created_at, j.id
                LIMIT 1
                FOR UPDATE OF j, r SKIP LOCKED
                """
            )

            job = cursor.fetchone()

            # 2. 실행 가능한 Job이 없는 경우
            if job is None:
                return None

            # 3. 상태 전이 검증
            validate_transition("QUEUED", "RUNNING")

            # 4. Job 상태 변경
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'RUNNING',
                    worker_id = %s,
                    attempts = attempts + 1,
                    lease_expires_at = NOW() + INTERVAL '30 seconds',
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'QUEUED'
                RETURNING *
                """,
                (worker_id, job["id"]),
            )

            claimed_job = cursor.fetchone()

            if claimed_job is None:
                raise RuntimeError("Job claim conflict")

            # 5. Run 상태 변경
            cursor.execute(
                """
                UPDATE runs
                SET status = 'RUNNING',
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'QUEUED'
                RETURNING *
                """,
                (job["run_id"],),
            )

            updated_run = cursor.fetchone()

            if updated_run is None:
                raise RuntimeError("Run status conflict")

            # 6. 획득한 Job 반환
            return claimed_job


# 직접 실행 테스트
if __name__ == "__main__":

    job = claim_job("worker-1")

    if job is None:
        print("No available jobs")

    else:
        print("\n===== CLAIMED JOB =====")

        print(json.dumps(
            job,
            indent=4,
            ensure_ascii=False,
            default=str,
        ))