from psycopg.rows import dict_row

from app.storage.database import get_connection
from app.storage.step_repository import (
    save_step,
    JobOwnershipLostError,
)


def main():

    # 현재 실행 중인 Job 조회
    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(
                """
                SELECT j.*
                FROM jobs j
                JOIN runs r ON j.run_id = r.id
                WHERE j.status = 'RUNNING'
                  AND j.lease_expires_at > NOW()
                  AND r.current_step = 0
                  AND r.service = 'payment'
                ORDER BY j.created_at DESC
                LIMIT 1
                """
            )

            job = cursor.fetchone()

    if job is None:
        print("No running job found")
        return

    print(f"[JOB ID] {job['id']}")
    print(f"[WORKER ID] {job['worker_id']}")
    print(f"[CURRENT TOKEN] {job['attempts']}")

    # 이전 Worker의 Token 모사
    stale_job = job.copy()

    stale_job["attempts"] -= 1

    print(f"[STALE TOKEN] {stale_job['attempts']}")

    try:

        save_step(
            job=stale_job,
            step_number=1,
            action={
                "type": "tool_call",
                "name": "search_logs",
                "arguments": {
                    "service": "payment",
                },
            },
            result=["Stale worker result"],
            context={
                "service": "payment",
                "logs": ["Stale worker result"],
                "manual": None,
                "history": [],
            },
            used_tokens=100,
        )

        print("[FAIL] Invalid token accepted")

    except JobOwnershipLostError as error:

        print(f"[FENCING] {error}")
        print("[PASS] Invalid token rejected")


if __name__ == "__main__":
    main()