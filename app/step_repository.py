import json

from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.database import get_connection
from app.run_repository import create_run, update_run_status


def save_step(
    run_id: UUID,
    step_number: int,
    action: dict,
    result,
    context: dict,
    used_tokens: int,
) -> dict:

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # 1. 실행 이력 저장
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

            # 2. Run의 현재 실행 상태 갱신
            cursor.execute(
                """
                UPDATE runs
                SET current_step = %s,
                    context = %s,
                    used_tokens = %s,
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
                    run_id,
                    step_number - 1,
                ),
            )

            updated_run = cursor.fetchone()

            # 3. 상태 충돌 발생 시 예외 처리
            if updated_run is None:
                raise RuntimeError("Step update conflict")

            return updated_run


# 실행 이력 조회
def get_steps(run_id: UUID) -> list[dict]:

    with get_connection() as conn:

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


# 직접 실행 테스트
if __name__ == "__main__":

    # Run 생성
    created_run = create_run("payment")

    run_id = created_run["id"]

    # 실행 상태 변경
    update_run_status(
        run_id,
        "QUEUED",
        "RUNNING",
    )

    # Tool 호출 모사
    action = {
        "type": "tool_call",
        "name": "search_logs",
        "arguments": {
            "service": "payment",
        },
    }

    # Tool 실행 결과 모사
    result = [
        "ERROR: Database connection timeout",
        "ERROR: Failed to acquire connection",
    ]

    # Context 업데이트
    context = created_run["context"]
    context["logs"] = result

    # 실행 이력 저장
    updated_run = save_step(
        run_id=run_id,
        step_number=1,
        action=action,
        result=result,
        context=context,
        used_tokens=100,
    )

    print("\n===== UPDATED RUN =====")
    print(json.dumps(
        updated_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))

    # 실행 이력 조회
    steps = get_steps(run_id)

    print("\n===== EXECUTION HISTORY =====")
    print(json.dumps(
        steps,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))