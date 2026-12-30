from uuid import UUID

from psycopg.rows import dict_row

from app.storage.database import pooled_connection
from app.storage.state_machine import validate_transition


# 한 번에 되살릴 수 있는 작업 수
MAX_RUNS = 10

# 조회 도구가 멈춰서(ToolTimeoutError) 재시도 한도까지 실패한 작업
RECOVERABLE = """
    r.status = 'FAILED'
    AND j.status = 'FAILED'
    AND j.failure_count >= j.max_attempts
    AND starts_with(r.error_message, 'Tool timed out')
"""


# 1. 다시 실행할 수 있는 작업 조회. 오래된 것부터 MAX_RUNS건만 준다.
def list_failed_runs() -> dict:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute("SET LOCAL statement_timeout = '2s'")

            cursor.execute(
                f"""
                SELECT r.id::text AS run_id, r.service,
                       r.error_message AS error,
                       COUNT(*) OVER () AS total
                FROM runs r
                JOIN jobs j ON j.run_id = r.id
                WHERE {RECOVERABLE}
                ORDER BY r.updated_at, r.id
                LIMIT %s
                """,
                (MAX_RUNS,),
            )

            rows = cursor.fetchall()

    return {
        "total": rows[0]["total"] if rows else 0,
        "runs": [
            {
                "number": number, "run_id": row["run_id"],
                "service": row["service"], "error": row["error"],
            }
            for number, row in enumerate(rows, start=1)
        ],
    }


# 2. 승인된 작업을 모두 다시 대기시킨다. 하나라도 안 되면 아무것도 바꾸지 않는다.
def requeue_runs(idempotency_key: str, run_ids: list[str]) -> None:

    ids = sorted(UUID(run_id) for run_id in run_ids)

    validate_transition("FAILED", "QUEUED")

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Tool 제한 시간(10초) 뒤에 되살아나지 않도록 먼저 취소한다.
            # 연결 대기 5초 + 쿼리 4개 각 1초
            cursor.execute("SET LOCAL statement_timeout = '1s'")

            # 재실행 예약과 함께 커밋되므로 기록이 있으면 이미 예약된 것이다.
            cursor.execute(
                """
                INSERT INTO recoveries (idempotency_key, run_ids)
                VALUES (%s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING idempotency_key
                """,
                (idempotency_key, ids),
            )

            if cursor.fetchone() is None:

                cursor.execute(
                    "SELECT run_ids FROM recoveries WHERE idempotency_key = %s",
                    (idempotency_key,),
                )

                if cursor.fetchone()["run_ids"] != ids:
                    raise ValueError("Idempotency key conflict")

                print("[RECOVERY] Already requeued")

                return

            # 목록을 본 뒤 상태가 바뀌었을 수 있어 잠그고 다시 확인한다.
            cursor.execute(
                f"""
                SELECT r.id
                FROM runs r
                JOIN jobs j ON j.run_id = r.id
                WHERE r.id = ANY(%s) AND {RECOVERABLE}
                ORDER BY r.id
                FOR UPDATE OF j, r
                """,
                (ids,),
            )

            if [row["id"] for row in cursor.fetchall()] != ids:
                raise ValueError("Run is not recoverable")

            # attempts는 소유권 검증에 쓰므로 그대로 둔다.
            cursor.execute(
                """
                UPDATE jobs
                SET status = 'QUEUED',
                    failure_count = 0,
                    available_at = NOW(),
                    updated_at = NOW()
                WHERE run_id = ANY(%s)
                """,
                (ids,),
            )

            cursor.execute(
                """
                UPDATE runs
                SET status = 'QUEUED',
                    error_message = NULL,
                    updated_at = NOW()
                WHERE id = ANY(%s)
                """,
                (ids,),
            )

            print(f"[RECOVERY] {len(ids)} runs requeued")
