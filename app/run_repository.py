import json

from uuid import UUID

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app.database import get_connection


# Run 생성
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


# Run 조회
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


# 직접 실행 테스트
if __name__ == "__main__":

    created_run = create_run("payment")

    print("\n===== CREATED RUN =====")
    print(json.dumps(
        created_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))

    found_run = get_run(created_run["id"])

    print("\n===== FOUND RUN =====")
    print(json.dumps(
        found_run,
        indent=4,
        ensure_ascii=False,
        default=str,
    ))