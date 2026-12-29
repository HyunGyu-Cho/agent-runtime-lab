import random

from psycopg.rows import dict_row

from app.events import emit
from app.storage.database import pooled_connection
from app.storage.state_machine import validate_transition


# 1. Worker가 실행할 Job 획득
def claim_job(worker_id: str) -> dict | None:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 실행 가능한 Job 조회 및 Lock 획득
            # QUEUED로 바뀔 때마다 updated_at이 저장되므로 대기 시작 시각이 된다.
            cursor.execute(
                """
                SELECT j.*,
                       EXTRACT(EPOCH FROM (
                           clock_timestamp()
                           - GREATEST(j.updated_at, j.available_at)
                       ))::float8 AS wait_seconds
                FROM jobs j
                JOIN runs r ON j.run_id = r.id
                WHERE j.status = 'QUEUED'
                  AND r.status = 'QUEUED'
                  AND j.available_at <= NOW()
                  AND j.failure_count < j.max_attempts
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

    # 커밋된 획득만 기록
    emit(
        "job_claimed",
        job_id=claimed_job["id"],
        run_id=claimed_job["run_id"],
        worker_id=worker_id,
        attempt=claimed_job["attempts"],
        wait_seconds=round(max(job["wait_seconds"], 0.0), 6),
    )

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

    with pooled_connection() as conn:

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



# 5. 일시적 오류가 난 Job을 잠시 뒤 다시 실행하도록 예약
# 한도에 닿으면 실패로 끝낸다. 저장한 상태를 반환한다.
def retry_job(job: dict, error_message: str) -> str:

    # Lease 만료와 합쳐서 센다.
    failure_count = job["failure_count"] + 1

    if failure_count >= job["max_attempts"]:

        next_status = "FAILED"

        delay = 0

    else:

        next_status = "QUEUED"

        error_message = None

        # 약 1초, 4초 뒤. 함께 실패한 Job이 한꺼번에 몰리지 않게 흩는다.
        delay = 4 ** (failure_count - 1) * random.uniform(0.75, 1.25)

    validate_transition("RUNNING", next_status)

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 소유권 검증 및 상태 변경
            cursor.execute(
                """
                UPDATE jobs
                SET status = %s,
                    failure_count = %s,
                    available_at = NOW() + %s * INTERVAL '1 second',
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
                    failure_count,
                    delay,
                    job["id"],
                    job["worker_id"],
                    job["attempts"],
                ),
            )

            updated_job = cursor.fetchone()

            if updated_job is None:
                raise RuntimeError("Job ownership conflict")

            cursor.execute(
                """
                UPDATE runs
                SET status = %s,
                    error_message = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                RETURNING id
                """,
                (next_status, error_message, updated_job["run_id"]),
            )

            if cursor.fetchone() is None:
                raise RuntimeError("Run status conflict")

    return next_status


# Job 소유권 만료 시간 연장
def renew_lease(job: dict) -> bool:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                UPDATE jobs
                SET lease_expires_at =
                    clock_timestamp() + INTERVAL '30 seconds',
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                  AND worker_id = %s
                  AND attempts = %s
                  AND lease_expires_at > clock_timestamp()
                RETURNING id
                """,
                (
                    job["id"],
                    job["worker_id"],
                    job["attempts"],
                ),
            )

            result = cursor.fetchone()

            return result is not None


# 저장된 STEP은 유지하고 만료된 작업을 회수한다.
def recover_expired_jobs():

    recovered = []

    with pooled_connection() as conn:
        with conn.cursor() as cur:

            cur.execute(
                """
                SELECT j.id, j.run_id,
                       j.failure_count, j.max_attempts
                FROM jobs j
                JOIN runs r ON j.run_id = r.id
                WHERE j.status = 'RUNNING'
                  AND j.lease_expires_at <= NOW()
                  AND r.status = 'RUNNING'
                FOR UPDATE OF j, r SKIP LOCKED
                """
            )

            expired_jobs = cur.fetchall()

            for job_id, run_id, failure_count, max_attempts in expired_jobs:

                # attempts는 소유권 검증용이며 승인 후 재개에도 증가한다.
                # 재시도 한도는 실제 만료 횟수로 판단한다.
                failure_count += 1

                if failure_count >= max_attempts:
                    status = "FAILED"
                    error_message = "Maximum attempts exceeded"
                else:
                    status = "QUEUED"
                    error_message = None

                cur.execute(
                    """
                    UPDATE jobs
                    SET status = %s,
                        failure_count = %s,
                        worker_id = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (status, failure_count, job_id),
                )

                cur.execute(
                    """
                    UPDATE runs
                    SET status = %s,
                        error_message = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (status, error_message, run_id),
                )

                recovered.append((job_id, run_id, status, failure_count))

    # 커밋된 회수만 기록
    for job_id, run_id, status, failure_count in recovered:

        emit(
            "job_expired",
            job_id=job_id,
            run_id=run_id,
            status=status,
            failure_count=failure_count,
        )

    return len(recovered)
