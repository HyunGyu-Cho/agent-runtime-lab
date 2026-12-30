import os

from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

# app을 불러오기 전에 정한다. .env는 이미 있는 값을 덮어쓰지 않는다.
os.environ["LLM_PROVIDER"] = "fake"

import psycopg
import pytest

from psycopg.rows import dict_row

from app.runtime.tool_process import ToolTimeoutError
from app.storage.database import close_pool, get_connection
from app.storage.job_repository import claim_job, recover_expired_jobs
from app.storage.run_repository import create_run, get_run
from app.worker import process_job


ROOT = Path(__file__).resolve().parents[1]

# 테스트를 나눠 동시에 실행할 때는 접미사로 DB를 분리한다.
TEST_DB = "agent_runtime_test" + os.getenv("TEST_DB_SUFFIX", "")


# 테스트에서 바꾼 도구는 다른 프로세스로 보낼 수 없어 스레드에서 실행한다.
# 실제 프로세스는 test_tool_process.py에서 검사한다.
@pytest.fixture(autouse=True)
def local_tools(monkeypatch):

    executor = ThreadPoolExecutor()

    def call(function, args, timeout):

        future = executor.submit(function, **args)

        if not wait([future], timeout).done:
            raise ToolTimeoutError("Tool timed out")

        return future.result()

    monkeypatch.setattr("app.runtime.gateway.tool_process.call", call)

    yield

    executor.shutdown(wait=False)


# 테스트가 실제 LLM에 연결하지 못하게 한다. 필요한 테스트만 다시 바꾼다.
@pytest.fixture(autouse=True)
def no_llm_client(monkeypatch):

    def blocked(settings):
        raise AssertionError("LLM client is blocked in tests")

    monkeypatch.setattr("app.runtime.llm.create_client", blocked)


# ===== 테스트 전용 DB =====

@pytest.fixture(scope="module")
def database():

    # 개발용 DB 대신 별도 DB를 만들고 끝나면 삭제한다.
    try:
        admin = get_connection()
    except psycopg.OperationalError as error:
        pytest.skip(f"PostgreSQL unavailable: {error}")

    admin.autocommit = True

    # 다른 DB에 연결된 풀을 이어서 쓰지 않는다.
    close_pool()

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
            close_pool()
            admin.execute(drop)
            admin.close()


@pytest.fixture
def db(database, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "1")

    # API를 같은 프로세스에서 켜는 테스트가 풀을 새로 열 수 있게 한다.
    close_pool()

    with get_connection() as conn:

        assert conn.info.dbname == TEST_DB

        conn.execute(
            "TRUNCATE runs, jobs, run_steps, approvals, tickets, recoveries"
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
