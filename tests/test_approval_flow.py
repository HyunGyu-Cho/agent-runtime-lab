import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from pathlib import Path
from unittest.mock import Mock

import psycopg
import pytest
import uvicorn

from psycopg.rows import dict_row

from app.api import app
from app.storage.approval_repository import approve_approval, reject_approval
from app.storage.database import get_connection
from app.runtime.gateway import ApprovalRequired, execute_tool
from app.storage.job_repository import claim_job, recover_expired_jobs
from app.runtime.llm import FakeLLM
from app.runtime.registry import TOOL_REGISTRY
from app.storage.run_repository import create_run, get_run
from app.worker import process_job


ROOT = Path(__file__).resolve().parents[1]

TEST_DB = "agent_runtime_test"

TICKET_ARGS = {
    "title": "Database connection timeout",
    "team": "infra",
    "priority": "HIGH",
}


# ===== 테스트 전용 DB =====

@pytest.fixture(scope="module")
def database():

    # 개발용 DB 대신 별도 DB를 만들고 끝나면 삭제한다.
    try:
        admin = get_connection()
    except psycopg.OperationalError as error:
        pytest.skip(f"PostgreSQL unavailable: {error}")

    admin.autocommit = True

    drop = f"DROP DATABASE IF EXISTS {TEST_DB} WITH (FORCE)"

    with pytest.MonkeyPatch.context() as patch:

        try:
            admin.execute(drop)
            admin.execute(f"CREATE DATABASE {TEST_DB}")

            patch.setenv("POSTGRES_DB", TEST_DB)

            for path in sorted((ROOT / "sql").glob("*.sql")):
                with get_connection() as conn:
                    conn.execute(path.read_text(encoding="utf-8"))

            yield

        finally:
            admin.execute(drop)
            admin.close()


@pytest.fixture
def db(database, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "1")

    with get_connection() as conn:

        assert conn.info.dbname == TEST_DB

        conn.execute(
            "TRUNCATE runs, jobs, run_steps, approvals, tickets"
        )


def query(sql, *params):

    with get_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            cursor.execute(sql, params)

            return cursor.fetchall()


def work_once(worker_id="worker"):

    recover_expired_jobs()

    job = claim_job(worker_id)

    if job is not None:
        process_job(job)

    return job


def expire_lease():

    with get_connection() as conn:

        conn.execute(
            """
            UPDATE jobs
            SET lease_expires_at = NOW() - INTERVAL '1 second'
            WHERE status = 'RUNNING'
            """
        )


def request_ticket_approval():

    run_id = create_run("payment")["id"]

    assert work_once("worker-a") is not None

    assert get_run(run_id)["status"] == "WAITING_APPROVAL"

    [approval] = query(
        "SELECT * FROM approvals WHERE run_id = %s", run_id
    )

    return run_id, approval


def assert_completed(run_id):

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == ("COMPLETED", None)

    [job] = query("SELECT * FROM jobs WHERE run_id = %s", run_id)

    assert job["status"] == "COMPLETED"

    steps = query(
        "SELECT * FROM run_steps WHERE run_id = %s ORDER BY step_number",
        run_id,
    )

    assert [(s["step_number"], s["tool_name"]) for s in steps] == [
        (1, "search_logs"),
        (2, "get_runbook"),
        (3, "create_ticket"),
        (4, None),
    ]

    [ticket] = query("SELECT * FROM tickets")

    assert steps[2]["result"]["ticket_id"] == str(ticket["id"])

    return ticket


# ===== C1. 승인 후 재개 =====

def test_approved_run_completes_with_one_ticket(db):

    run_id, approval = request_ticket_approval()

    assert query("SELECT * FROM tickets") == []

    approve_approval(approval["id"], "tester")

    work_once("worker-b")

    ticket = assert_completed(run_id)

    assert ticket["idempotency_key"] == approval["idempotency_key"]

    assert get_run(run_id)["used_tokens"] == 400


# 재개 시점의 LLM 제안이 달라져도 승인한 내용만 실행한다.
def test_resume_executes_the_approved_action(db, monkeypatch):

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    original = FakeLLM.decide

    def changed_decide(self, context):

        action = original(self, context)

        if action.get("name") == "create_ticket":
            action["arguments"]["title"] = "Not approved"

        return action

    monkeypatch.setattr("app.runtime.agent.FakeLLM.decide", changed_decide)

    work_once("worker-b")

    assert assert_completed(run_id)["title"] == TICKET_ARGS["title"]


# ===== C2. 티켓 생성 직후 프로세스 종료 =====

CRASH_WORKER = """
import os
import app.runtime.agent
from app.storage.job_repository import claim_job
from app.worker import process_job

original = app.runtime.agent.save_step

def crash_before_save(**kwargs):
    if kwargs["action"].get("name") == "create_ticket":
        os._exit(42)
    return original(**kwargs)

app.runtime.agent.save_step = crash_before_save
process_job(claim_job("worker-crash"))
"""


def test_crash_after_ticket_does_not_duplicate(db):

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    crashed = subprocess.run(
        [sys.executable, "-c", CRASH_WORKER],
        cwd=ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert crashed.returncode == 42, crashed.stdout + crashed.stderr

    # 티켓은 생겼지만 단계는 저장되지 않은 상태
    [before] = query("SELECT * FROM tickets")

    assert get_run(run_id)["current_step"] == 2

    expire_lease()

    work_once("worker-b")

    assert assert_completed(run_id)["id"] == before["id"]


# ===== C3. 승인 거절 =====

def test_rejected_run_is_cancelled(db):

    run_id, approval = request_ticket_approval()

    reject_approval(approval["id"], "tester", "not needed")

    assert work_once("worker-b") is None

    assert get_run(run_id)["status"] == "CANCELLED"

    assert query("SELECT status FROM jobs") == [{"status": "CANCELLED"}]

    assert query("SELECT * FROM tickets") == []


# ===== C4. 승인 전에는 실행하지 않는다 =====

def test_waiting_run_is_not_claimed(db):

    run_id, _ = request_ticket_approval()

    assert work_once("worker-b") is None

    assert get_run(run_id)["status"] == "WAITING_APPROVAL"

    assert query("SELECT status FROM jobs") == [
        {"status": "WAITING_APPROVAL"}
    ]

    assert query("SELECT * FROM tickets") == []


# 유효하지 않은 승인 차단 (DB 불필요)

@pytest.fixture
def ticket_tool(monkeypatch):

    tool = Mock(return_value={"ticket_id": "TICKET-001"})

    monkeypatch.setitem(
        TOOL_REGISTRY["create_ticket"], "function", tool
    )

    return tool


def execute_ticket(approval, agent_scopes=("ticket:create",)):

    return execute_tool(
        {
            "type": "tool_call",
            "name": "create_ticket",
            "arguments": dict(TICKET_ARGS),
        },
        {
            "user_scopes": ["ticket:create"],
            "agent_scopes": list(agent_scopes),
            "worker_mode": True,
        },
        time.monotonic() + 30,
        approval=approval,
    )


def make_approval(**changes):

    return {
        "status": "APPROVED",
        "tool_name": "create_ticket",
        "arguments": dict(TICKET_ARGS),
        "idempotency_key": "run:3:create_ticket",
        **changes,
    }


def test_valid_approval_passes_idempotency_key(ticket_tool):

    execute_ticket(make_approval())

    ticket_tool.assert_called_once_with(
        **TICKET_ARGS,
        idempotency_key="run:3:create_ticket",
    )


def test_missing_approval_requests_one(ticket_tool):

    with pytest.raises(ApprovalRequired):
        execute_ticket(None)

    ticket_tool.assert_not_called()


@pytest.mark.parametrize("changes", [
    {"status": "PENDING"},
    {"status": "REJECTED"},
    {"tool_name": "delete_ticket"},
    {"arguments": {**TICKET_ARGS, "priority": "LOW"}},
])
def test_invalid_approval_is_denied(ticket_tool, changes):

    with pytest.raises(PermissionError, match="approval"):
        execute_ticket(make_approval(**changes))

    ticket_tool.assert_not_called()


def test_approval_does_not_bypass_scope(ticket_tool):

    with pytest.raises(PermissionError, match="Agent scope denied"):
        execute_ticket(make_approval(), agent_scopes=())

    ticket_tool.assert_not_called()


# ===== C5. 승인 대기는 실패 횟수에 포함하지 않는다 =====

def test_approval_on_third_attempt_can_resume(db):

    run_id = create_run("payment")["id"]

    for _ in range(2):

        recover_expired_jobs()

        assert claim_job("worker-crash") is not None

        expire_lease()

    work_once("worker-a")

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    assert work_once("worker-b") is not None, "approved job is stuck"

    assert_completed(run_id)


# 승인 전후로 한 번씩 만료되면 시도는 세 번이지만 만료는 두 번이다.
def test_expiration_before_and_after_approval_can_resume(db):

    run_id = create_run("payment")["id"]

    assert claim_job("worker-crash") is not None

    expire_lease()

    work_once("worker-a")

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    assert claim_job("worker-crash")["attempts"] == 3

    expire_lease()

    assert work_once("worker-b") is not None, "run failed too early"

    assert_completed(run_id)

    assert query("SELECT failure_count FROM jobs") == [
        {"failure_count": 2}
    ]


def test_third_expiration_fails_run(db):

    run_id = create_run("payment")["id"]

    for _ in range(3):

        recover_expired_jobs()

        assert claim_job("worker-crash") is not None

        expire_lease()

    assert work_once("worker-b") is None

    run = get_run(run_id)

    assert run["status"] == "FAILED"

    assert run["error_message"] == "Maximum attempts exceeded"


# ===== C6. API 중복 승인 =====

@pytest.fixture
def api_url(db):

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    )

    thread = threading.Thread(target=server.run, daemon=True)

    thread.start()

    deadline = time.monotonic() + 10

    while not server.started:

        assert time.monotonic() < deadline, "API did not start"

        time.sleep(0.02)

    port = server.servers[0].sockets[0].getsockname()[1]

    yield f"http://127.0.0.1:{port}"

    server.should_exit = True

    thread.join(timeout=10)


def post(url, body):

    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )

    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def test_duplicate_api_approval_creates_one_ticket(api_url):

    run_id, approval = request_ticket_approval()

    url = f"{api_url}/approvals/{approval['id']}/approve"

    assert post(url, {"decided_by": "tester"}) == 200

    assert post(url, {"decided_by": "tester"}) == 409

    work_once("worker-b")

    # 완료 후 다시 승인해도 새 작업이 생기지 않는다.
    assert post(url, {"decided_by": "tester"}) == 409

    assert work_once("worker-c") is None

    assert_completed(run_id)
