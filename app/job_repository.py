from psycopg.rows import dict_row

from app.database import get_connection
from app.state_machine import validate_transition


# 1. Worker가 실행할 Job 획득
def claim_job(worker_id: str) -> dict | None:

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 실행 가능한 Job 조회 및 Lock 획득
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

            # 실행 가능한 Job이 없는 경우
            if job is None:
                return None

            # 상태 전이 검증
            validate_transition("QUEUED", "RUNNING")

            # Job 상태 변경 및 Worker 할당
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

            # Run 상태 변경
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

            return claimed_job


# 2. Job 종료 공통 처리
def finish_job(
    job: dict,
    next_status: str,
    result: str | None,
    error_message: str | None,
) -> None:

    # 종료 상태 검증
    if next_status not in ("COMPLETED", "FAILED"):
        raise ValueError("Invalid finish status")

    # 상태 전이 검증
    validate_transition("RUNNING", next_status)

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Job 소유권 검증 및 상태 변경
            cursor.execute(
                """
                UPDATE jobs
                SET status = %s,
                    worker_id = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                  AND worker_id = %s
                  AND attempts = %s
                  AND lease_expires_at > clock_timestamp()
                RETURNING run_id
                """,
                (
                    next_status,
                    job["id"],
                    job["worker_id"],
                    job["attempts"],
                ),
            )

            updated_job = cursor.fetchone()

            if updated_job is None:
                raise RuntimeError("Job ownership conflict")

            # Run 상태 및 실행 결과 저장
            cursor.execute(
                """
                UPDATE runs
                SET status = %s,
                    result = %s,
                    error_message = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                RETURNING id
                """,
                (
                    next_status,
                    result,
                    error_message,
                    updated_job["run_id"],
                ),
            )

            updated_run = cursor.fetchone()

            if updated_run is None:
                raise RuntimeError("Run status conflict")


# 3. Job 성공 처리
def complete_job(job: dict, result: str) -> None:

    finish_job(
        job=job,
        next_status="COMPLETED",
        result=result,
        error_message=None,
    )


# 4. Job 실패 처리
def fail_job(job: dict, error_message: str) -> None:

    finish_job(
        job=job,
        next_status="FAILED",
        result=None,
        error_message=error_message,
    )