import json

from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.storage.database import pooled_connection
from app.storage.state_machine import validate_transition


# 같은 멱등성 키로 내용이 다른 요청을 보낸 경우의 예외
class IdempotencyKeyReusedError(RuntimeError):
    pass


# 1. Run 생성 및 Job 등록
# 같은 요청자가 같은 멱등성 키로 다시 요청하면 기존 Run을 돌려준다.
def create_run(
    service: str,
    requested_by: str | None = None,
    idempotency_key: str | None = None,
) -> dict:

    context = {
        "service": service,
        "logs": None,
        "manual": None,
        "history": [],
    }

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Run 생성. 같은 키가 동시에 오면 먼저 온 요청이 끝날 때까지 기다린다.
            cursor.execute(
                """
                INSERT INTO runs (
                    service,
                    context,
                    requested_by,
                    idempotency_key
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (requested_by, idempotency_key)
                    WHERE idempotency_key IS NOT NULL
                    DO NOTHING
                RETURNING *
                """,
                (service, Jsonb(context), requested_by, idempotency_key),
            )

            created_run = cursor.fetchone()

            # 이미 접수한 요청이면 Job을 새로 만들지 않는다.
            if created_run is None:

                cursor.execute(
                    """
                    SELECT *
                    FROM runs
                    WHERE requested_by = %s
                      AND idempotency_key = %s
                    """,
                    (requested_by, idempotency_key),
                )

                existing_run = cursor.fetchone()

                if existing_run["service"] != service:

                    raise IdempotencyKeyReusedError(
                        "Idempotency-Key already used for another request"
                    )

                return existing_run

            # Job Queue에 작업 등록
            cursor.execute(
                """
                INSERT INTO jobs (
                    run_id
                )
                VALUES (%s)
                """,
                (created_run["id"],),
            )

            return created_run


# 2. Run 조회
def get_run(run_id: UUID) -> dict | None:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                SELECT *
                FROM runs
                WHERE id = %s
                """,
                (run_id,),
            )

            result = cursor.fetchone()

            return result


# 3. Run 상태 변경
def update_run_status(
    run_id: UUID,
    current_status: str,
    next_status: str,
) -> dict:

    # 상태 전이 규칙 검증
    validate_transition(current_status, next_status)

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Atomic Conditional Update
            cursor.execute(
                """
                UPDATE runs
                SET status = %s,
                    updated_at = NOW()
                WHERE id = %s
                  AND status = %s
                RETURNING *
                """,
                (next_status, run_id, current_status),
            )

            result = cursor.fetchone()

            # 존재하지 않는 Run 또는 상태 충돌
            if result is None:
                raise RuntimeError(
                    "Run not found or status conflict"
                )

            return result


# 4. 직접 실행 테스트
if __name__ == "__main__":

    # Run 생성 및 Job 등록
    created_run = create_run("payment")

    print("\n===== CREATED RUN =====")
    print(json.dumps(
        created_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))

    # 생성된 Run 조회
    found_run = get_run(created_run["id"])

    print("\n===== FOUND RUN =====")
    print(json.dumps(
        found_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))