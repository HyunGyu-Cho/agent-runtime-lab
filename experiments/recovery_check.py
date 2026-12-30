"""장애 실험이 끝난 DB에서 미완료, 중복, 누락을 찾는다.

load_lab.py는 불러오기만 해도 접속 DB를 바꾸므로 테스트할 수 있게 분리했다.
"""

from collections import Counter

from psycopg.rows import dict_row


# 승인 실습 모드(APPROVAL_LAB=1)에서 정상 실행 순서
EXPECTED_STEPS = {
    "payment": ["search_logs", "get_runbook", "create_ticket", "finish"],
    "order": ["search_logs", "get_runbook", "finish"],
}


def load_runs(conn) -> list[dict]:

    # 티켓에는 run_id가 없어 멱등성 키의 앞부분으로 찾는다.
    return conn.cursor(row_factory=dict_row).execute(
        """
        SELECT r.id::text AS id, r.service, r.status, r.current_step,
               r.error_message,
               j.status AS job_status, j.failure_count, j.max_attempts,
               j.updated_at AS finished_at,
               ARRAY(
                   SELECT s.step_number FROM run_steps s
                   WHERE s.run_id = r.id ORDER BY s.step_number
               ) AS numbers,
               ARRAY(
                   SELECT COALESCE(s.tool_name, s.action_type)
                   FROM run_steps s
                   WHERE s.run_id = r.id ORDER BY s.step_number
               ) AS steps,
               (
                   SELECT COUNT(*) FROM approvals a WHERE a.run_id = r.id
               ) AS approvals,
               (
                   SELECT COUNT(*) FROM tickets t
                   WHERE split_part(t.idempotency_key, ':', 1) = r.id::text
               ) AS tickets
        FROM runs r
        LEFT JOIN jobs j ON j.run_id = r.id
        """
    ).fetchall()


# Run 하나에서 찾은 문제
def problems(run: dict) -> list[str]:

    found = []

    expected = EXPECTED_STEPS[run["service"]]

    steps = run["steps"]

    completed = run["status"] == "COMPLETED"

    if (
        run["status"] not in ("COMPLETED", "FAILED", "CANCELLED")
        or run["job_status"] != run["status"]
    ):
        found.append("unfinished")

    # 한도에 닿아 끝난 실패는 설계된 동작이므로 구분한다.
    if run["status"] == "FAILED":

        found.append(
            "failed_at_limit"
            if (run["failure_count"] or 0) >= (run["max_attempts"] or 0)
            else "failed_early"
        )

        # 답변까지 저장했으면 완료여야 한다.
        if "finish" in steps:
            found.append("failed_with_answer")

    # 번호가 겹치는 저장은 DB가 막으므로 같은 행동이 반복됐는지 본다.
    if len(set(steps)) < len(steps):
        found.append("duplicated_steps")

    if (
        run["numbers"] != list(range(1, run["current_step"] + 1))
        or (completed and set(expected) - set(steps))
    ):
        found.append("missing_steps")

    # 끝나지 않은 Run도 저장된 데까지는 정상 순서여야 한다.
    if steps != expected[:len(steps)]:
        found.append("wrong_order")

    if run["approvals"] > 1:
        found.append("duplicated_approvals")

    if run["tickets"] > 1:
        found.append("duplicated_tickets")

    if completed and "create_ticket" in expected and run["tickets"] == 0:
        found.append("missing_tickets")

    return found


PROBLEMS = (
    "unfinished", "failed_at_limit", "failed_early",
    "failed_with_answer",
    "duplicated_steps", "missing_steps", "wrong_order",
    "duplicated_approvals", "duplicated_tickets", "missing_tickets",
)


# 접수 응답(202)을 받은 Run ID와 DB를 대조해 문제별 건수를 센다.
def check(conn, accepted: list[str]) -> dict:

    runs = load_runs(conn)

    counts = Counter(name for run in runs for name in problems(run))

    # 승인된 요청의 키와 정확히 같지 않은 티켓
    [unapproved] = conn.execute(
        """
        SELECT COUNT(*) FROM tickets t
        WHERE NOT EXISTS (
            SELECT 1 FROM approvals a
            WHERE a.idempotency_key = t.idempotency_key
              AND a.status = 'APPROVED'
        )
        """
    ).fetchone()

    completed = sum(run["status"] == "COMPLETED" for run in runs)

    return {
        "runs": len(runs),
        "completed": completed,
        "completion_rate": round(completed / len(runs), 4) if runs else None,
        "lost_runs": len(set(accepted) - {run["id"] for run in runs}),
        **{name: counts[name] for name in PROBLEMS},
        "unapproved_tickets": unapproved,
    }
