import threading
import time

import psycopg
import pytest

from psycopg import errors
from psycopg_pool import PoolTimeout

from app.runtime.registry import TOOL_REGISTRY
from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection, is_transient
from app.storage.job_repository import (
    claim_job,
    recover_expired_jobs,
    retry_job,
)
from app.storage.run_repository import create_run, get_run
from app.storage.step_repository import save_step

from conftest import expire_lease, query, request_ticket_approval, work_once


@pytest.fixture
def no_approval(db, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "0")


def get_job():

    [job] = query("SELECT * FROM jobs")

    return job


def make_due():

    query("UPDATE jobs SET available_at = NOW() RETURNING id")


def assert_steps(run_id, count):

    steps = query(
        "SELECT step_number FROM run_steps WHERE run_id = %s"
        " ORDER BY step_number", run_id,
    )

    assert [s["step_number"] for s in steps] == list(range(1, count + 1))


# 처음 한 번만 원래 함수를 실행한 뒤 오류를 낸다.
def fail_once_after(function, error):

    failed = False

    def wrapper(*args, **kwargs):

        nonlocal failed

        result = function(*args, **kwargs)

        if not failed:

            failed = True

            raise error

        return result

    return wrapper


# ===== C1. 단계 저장 중 연결 끊김 =====

def test_job_resumes_after_connection_is_lost_while_saving(
    no_approval, monkeypatch
):

    run_id = create_run("payment")["id"]

    original = TOOL_REGISTRY["get_runbook"]["function"]

    blocker = get_connection()

    killed = []

    def kill_blocked():

        deadline = time.monotonic() + 5

        while not killed and time.monotonic() < deadline:

            killed.extend(query(
                """
                SELECT pg_terminate_backend(pid) FROM pg_stat_activity
                WHERE datname = current_database()
                  AND wait_event_type = 'Lock'
                """
            ))

            time.sleep(0.01)

        blocker.rollback()

    thread = threading.Thread(target=kill_blocked)

    # 2단계 저장이 runs 행에서 멈추게 하고 그 연결을 끊는다.
    def tool(**kwargs):

        blocker.execute(
            "SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,)
        )

        thread.start()

        return original(**kwargs)

    monkeypatch.setitem(TOOL_REGISTRY["get_runbook"], "function", tool)

    work_once("worker-a")

    thread.join()

    blocker.close()

    assert len(killed) == 1

    run = get_run(run_id)

    # 저장된 1단계는 남고 재시도를 기다린다.
    assert (run["status"], run["current_step"]) == ("QUEUED", 1)

    monkeypatch.setitem(TOOL_REGISTRY["get_runbook"], "function", original)

    make_due()

    work_once("worker-b")

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == ("COMPLETED", None)

    assert_steps(run_id, 3)


# ===== C2. 오류 구분 =====

@pytest.mark.parametrize("error, expected", [
    (psycopg.OperationalError("server closed the connection"), True),
    (PoolTimeout("no connection"), True),
    (errors.ConnectionFailure("x"), True),
    (errors.AdminShutdown("x"), True),
    (errors.CrashShutdown("x"), True),
    (errors.CannotConnectNow("x"), True),
    (errors.TooManyConnections("x"), True),
    (errors.DeadlockDetected("x"), True),
    (errors.SerializationFailure("x"), True),
    (errors.InvalidPassword("x"), False),
    (errors.DiskFull("x"), False),
    (errors.QueryCanceled("x"), False),
    (errors.UniqueViolation("x"), False),
    (errors.UndefinedTable("x"), False),
    (TimeoutError("tool"), False),
    (RuntimeError("x"), False),
])
def test_only_transient_database_errors_are_retried(error, expected):

    assert is_transient(error) is expected


@pytest.mark.parametrize("error", [
    errors.DiskFull("disk full"), TimeoutError("tool"),
])
def test_permanent_error_fails_immediately(no_approval, monkeypatch, error):

    run_id = create_run("payment")["id"]

    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"], "function",
        fail_once_after(lambda service: [], error),
    )

    work_once()

    assert get_run(run_id)["status"] == "FAILED"

    assert get_job()["failure_count"] == 0


# ===== C3. 저장은 됐지만 응답을 받지 못함 =====

def test_saved_step_is_not_repeated(no_approval, monkeypatch):

    run_id = create_run("payment")["id"]

    monkeypatch.setattr(
        "app.runtime.agent.save_step",
        fail_once_after(save_step, psycopg.OperationalError("lost")),
    )

    work_once("worker-a")

    assert get_run(run_id)["current_step"] == 1

    make_due()

    work_once("worker-b")

    assert get_run(run_id)["status"] == "COMPLETED"

    assert_steps(run_id, 3)


# ===== C4. 승인된 티켓 =====

def test_ticket_is_created_once_without_new_approval(db, monkeypatch):

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    monkeypatch.setitem(
        TOOL_REGISTRY["create_ticket"], "function",
        fail_once_after(
            TOOL_REGISTRY["create_ticket"]["function"],
            errors.AdminShutdown("lost"),
        ),
    )

    work_once("worker-b")

    assert get_run(run_id)["status"] == "QUEUED"

    assert len(query("SELECT 1 FROM tickets")) == 1

    make_due()

    work_once("worker-c")

    assert get_run(run_id)["status"] == "COMPLETED"

    assert len(query("SELECT 1 FROM tickets")) == 1

    assert len(query("SELECT 1 FROM approvals")) == 1


# ===== C5. 간격과 한도 =====

def test_retry_waits_longer_and_stops_at_the_limit(no_approval, monkeypatch):

    run_id = create_run("payment")["id"]

    def broken(run_id):

        raise psycopg.OperationalError("still down")

    monkeypatch.setattr("app.worker.get_run", broken)

    for count, low, high in [(1, 0.75, 1.25), (2, 3, 5)]:

        assert work_once() is not None

        job = get_job()

        assert (job["status"], job["failure_count"]) == ("QUEUED", count)

        delay = (job["available_at"] - job["updated_at"]).total_seconds()

        assert low <= delay <= high

        # 예정 시각 전에는 아무도 가져가지 않는다.
        assert work_once() is None

        make_due()

    work_once()

    assert (get_job()["status"], get_job()["failure_count"]) == ("FAILED", 3)

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == ("FAILED", "still down")


def test_retry_is_recorded_in_events(no_approval, monkeypatch, capsys):

    create_run("payment")

    monkeypatch.setattr(
        "app.worker.get_run",
        fail_once_after(get_run, psycopg.OperationalError("secret-host")),
    )

    work_once()

    output = capsys.readouterr().err

    assert '"outcome": "retry"' in output

    assert '"error_type": "OperationalError"' in output

    assert "secret-host" not in output


# ===== C6. 소유권 =====

def test_old_owner_cannot_schedule_a_retry(no_approval):

    create_run("payment")

    old = claim_job("worker-a")

    expire_lease()

    recover_expired_jobs()

    claim_job("worker-b")

    with pytest.raises(RuntimeError, match="ownership"):
        retry_job(old, "late")

    job = get_job()

    assert (job["status"], job["worker_id"]) == ("RUNNING", "worker-b")

    assert job["failure_count"] == 1
