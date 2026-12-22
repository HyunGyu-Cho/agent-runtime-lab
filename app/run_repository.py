import json

from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.database import get_connection
from app.state_machine import validate_transition


# 1. Run 생성
def create_run(service: str) -> dict:

    context = {
        "service": service,
        "logs": None,
        "manual": None,
        "history": [],
    }

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                INSERT INTO runs (service, context)
                VALUES (%s, %s)
                RETURNING *
                """,
                (service, Jsonb(context)),
            )

            result = cursor.fetchone()

            return result


# 2. Run 조회
def get_run(run_id: UUID) -> dict | None:

    with get_connection() as conn:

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

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 현재 상태가 일치하는 경우에만 변경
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

    # Run 생성
    created_run = create_run("payment")

    run_id = created_run["id"]

    print("\n===== CREATED RUN =====")
    print(json.dumps(
        created_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))

    # Worker 1 실행 시도
    print("\n===== WORKER 1 =====")

    updated_run = update_run_status(
        run_id,
        "QUEUED",
        "RUNNING",
    )

    print("Status:", updated_run["status"])

    # Worker 2 중복 실행 시도
    print("\n===== WORKER 2 =====")

    try:
        update_run_status(
            run_id,
            "QUEUED",
            "RUNNING",
        )

    except RuntimeError as error:
        print("Error:", error)

    # Worker 1 실행 완료 모사
    print("\n===== COMPLETED =====")

    completed_run = update_run_status(
        run_id,
        "RUNNING",
        "COMPLETED",
    )

    print("Status:", completed_run["status"])

    # 잘못된 상태 전이 시도
    print("\n===== INVALID TRANSITION =====")

    try:
        update_run_status(
            run_id,
            "COMPLETED",
            "RUNNING",
        )

    except ValueError as error:
        print("Error:", error)

    # 최종 DB 상태 조회
    final_run = get_run(run_id)

    print("\n===== FINAL RUN =====")
    print(json.dumps(
        final_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))