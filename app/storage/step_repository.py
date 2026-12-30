from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.storage.database import pooled_connection
from app.storage.state_machine import validate_transition


# Job 소유권 상실 전용 예외
class JobOwnershipLostError(RuntimeError):
    pass


# 실행 단계 저장
# 최종 답변이면 완료 상태까지 함께 저장한다. 따로 저장하면 그 사이에 끊겼을 때
# 답변이 있는 Run이 실패로 끝날 수 있다.
def save_step(
    job: dict,
    step_number: int,
    action: dict,
    result,
    context: dict,
    used_tokens: int,
) -> dict:

    run_id = job["run_id"]

    finished = action["type"] == "finish"

    if finished:
        validate_transition("RUNNING", "COMPLETED")

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 1. Fencing Token 검증 및 Job 잠금
            cursor.execute(
                """
                SELECT id
                FROM jobs
                WHERE id = %s
                  AND run_id = %s
                  AND worker_id = %s
                  AND attempts = %s
                  AND status = 'RUNNING'
                  AND lease_expires_at > clock_timestamp()
                FOR UPDATE
                """,
                (
                    job["id"],
                    run_id,
                    job["worker_id"],
                    job["attempts"],
                ),
            )

            owned_job = cursor.fetchone()

            # 소유권 검증 실패
            if owned_job is None:

                raise JobOwnershipLostError(
                    "Job ownership lost"
                )

            # 2. 실행 이력 저장
            cursor.execute(
                """
                INSERT INTO run_steps (
                    run_id,
                    step_number,
                    action_type,
                    tool_name,
                    arguments,
                    result
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    run_id,
                    step_number,
                    action["type"],
                    action.get("name"),
                    Jsonb(action.get("arguments")),
                    Jsonb(result),
                ),
            )

            # 3. Run의 현재 실행 상태 갱신
            cursor.execute(
                """
                UPDATE runs
                SET current_step = %s,
                    context = %s,
                    used_tokens = %s,
                    status = %s,
                    result = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = 'RUNNING'
                  AND current_step = %s
                RETURNING *
                """,
                (
                    step_number,
                    Jsonb(context),
                    used_tokens,
                    "COMPLETED" if finished else "RUNNING",
                    result if finished else None,
                    run_id,
                    step_number - 1,
                ),
            )

            updated_run = cursor.fetchone()

            # 4. 상태 충돌 발생 시 예외 처리
            if updated_run is None:

                raise RuntimeError(
                    "Step update conflict"
                )

            # 5. 최종 답변이면 Job 완료 (1번에서 소유권을 확인하고 잠갔다)
            if finished:

                cursor.execute(
                    """
                    UPDATE jobs
                    SET status = 'COMPLETED',
                        worker_id = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (job["id"],),
                )

            return updated_run


# 실행 이력 조회
def get_steps(run_id: UUID) -> list[dict]:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                SELECT *
                FROM run_steps
                WHERE run_id = %s
                ORDER BY step_number
                """,
                (run_id,),
            )

            return cursor.fetchall()