import pytest

from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import create_run
from experiments.recovery_check import PROBLEMS, check

from conftest import query, request_ticket_approval, work_once


def inspect(accepted=()):

    with get_connection() as conn:

        return check(conn, list(accepted))


def found(result):

    names = (*PROBLEMS, "lost_runs", "unapproved_tickets")

    return {name: result[name] for name in names if result[name]}


def execute(sql, *params):

    with get_connection() as conn:

        assert conn.execute(sql, params).rowcount > 0


# 정상으로 끝난 payment와 order Run
@pytest.fixture
def finished(db):

    payment, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    work_once()

    order = create_run("order")["id"]

    work_once()

    return payment, order


def test_normal_runs_have_no_problems(finished):

    result = inspect(str(run_id) for run_id in finished)

    assert found(result) == {}

    assert result["runs"] == result["completed"] == 2

    assert result["completion_rate"] == 1


# 단계 번호가 1~4로 이어져도 같은 도구가 두 번 저장된 것을 찾는다.
def test_repeated_tool_with_another_number_is_found(finished):

    _, order = finished

    execute(
        "UPDATE run_steps SET step_number = step_number + 10 "
        "WHERE run_id = %s AND step_number > 1", order,
    )

    execute(
        "UPDATE run_steps SET step_number = step_number - 9 "
        "WHERE run_id = %s AND step_number > 1", order,
    )

    execute(
        "INSERT INTO run_steps (run_id, step_number, action_type, tool_name) "
        "VALUES (%s, 2, 'tool_call', 'search_logs')", order,
    )

    execute("UPDATE runs SET current_step = 4 WHERE id = %s", order)

    assert found(inspect()) == {"duplicated_steps": 1, "wrong_order": 1}


def test_missing_middle_step_is_found(finished):

    payment, _ = finished

    execute(
        "DELETE FROM run_steps WHERE run_id = %s AND step_number = 2", payment
    )

    assert found(inspect()) == {"missing_steps": 1, "wrong_order": 1}


# 마지막 단계와 진행 번호가 함께 빠져 번호만으로는 알 수 없는 경우
def test_completed_run_without_the_last_step_is_found(finished):

    _, order = finished

    execute(
        "DELETE FROM run_steps WHERE run_id = %s AND step_number = 3", order
    )

    execute("UPDATE runs SET current_step = 2 WHERE id = %s", order)

    assert found(inspect()) == {"missing_steps": 1}


def test_second_ticket_is_found(finished):

    payment, _ = finished

    execute(
        "INSERT INTO tickets (idempotency_key, title, team, priority) "
        "VALUES (%s, 'title', 'infra', 'HIGH')", f"{payment}:4:create_ticket",
    )

    assert found(inspect()) == {
        "duplicated_tickets": 1, "unapproved_tickets": 1,
    }


def test_missing_ticket_is_found(finished):

    execute("DELETE FROM tickets")

    assert found(inspect()) == {"missing_tickets": 1}


def test_ticket_before_approval_is_found(db):

    _, approval = request_ticket_approval()

    execute(
        "INSERT INTO tickets (idempotency_key, title, team, priority) "
        "VALUES (%s, 'title', 'infra', 'HIGH')", approval["idempotency_key"],
    )

    # 승인을 기다리는 Run도 끝난 것으로 세지 않는다.
    assert found(inspect()) == {"unfinished": 1, "unapproved_tickets": 1}


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING"])
def test_unfinished_run_is_found(finished, status):

    _, order = finished

    execute("UPDATE runs SET status = %s WHERE id = %s", status, order)

    execute("UPDATE jobs SET status = %s WHERE run_id = %s", status, order)

    assert found(inspect()) == {"unfinished": 1}


@pytest.mark.parametrize("failures, expected", [
    (3, "failed_at_limit"),
    (1, "failed_early"),
])
def test_failure_at_the_limit_is_separated(finished, failures, expected):

    _, order = finished

    # 답변은 저장되지 않은 상태로 만든다.
    execute(
        "DELETE FROM run_steps WHERE run_id = %s AND step_number = 3", order
    )

    execute(
        "UPDATE runs SET status = 'FAILED', current_step = 2 WHERE id = %s",
        order,
    )

    execute(
        "UPDATE jobs SET status = 'FAILED', failure_count = %s "
        "WHERE run_id = %s", failures, order,
    )

    result = inspect()

    assert found(result) == {expected: 1}

    assert result["completion_rate"] == 0.5


def test_failed_run_with_an_answer_is_found(finished):

    _, order = finished

    execute("UPDATE runs SET status = 'FAILED' WHERE id = %s", order)

    execute(
        "UPDATE jobs SET status = 'FAILED', failure_count = 3 "
        "WHERE run_id = %s", order,
    )

    assert found(inspect()) == {
        "failed_at_limit": 1, "failed_with_answer": 1,
    }


def test_accepted_run_missing_from_database_is_found(finished):

    lost = "00000000-0000-0000-0000-000000000000"

    assert found(inspect([str(finished[0]), lost])) == {"lost_runs": 1}

    assert len(query("SELECT id FROM runs")) == 2
