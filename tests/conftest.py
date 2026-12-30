import http.client
import json
import os
import socket
import subprocess
import sys
import time

from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from pathlib import Path

# app을 불러오기 전에 정한다. .env는 이미 있는 값을 덮어쓰지 않는다.
os.environ["LLM_PROVIDER"] = "fake"

import psycopg
import pytest

from psycopg.rows import dict_row

from app.auth import create_key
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


# 테스트가 사용자의 키 파일을 읽거나 고치지 못하게 한다.
@pytest.fixture(autouse=True)
def keys_path(tmp_path, monkeypatch):

    path = tmp_path / "api-keys"

    monkeypatch.setenv("API_KEYS_FILE", str(path))

    return path


# 역할별 임시 키의 원문. 요청자는 lee, 승인자는 kim이다.
@pytest.fixture
def api_keys(keys_path):

    return {
        "requester": create_key("lee", "requester", keys_path),
        "approver": create_key("kim", "approver", keys_path),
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


def request_ticket_approval(requested_by=None):

    run_id = create_run("payment", requested_by)["id"]

    assert work_once("worker-a") is not None

    assert get_run(run_id)["status"] == "WAITING_APPROVAL"

    [approval] = query(
        "SELECT * FROM approvals WHERE run_id = %s", run_id
    )

    return run_id, approval


def wait_until(condition, seconds=5):

    deadline = time.monotonic() + seconds

    while not condition():

        assert time.monotonic() < deadline, "시간 안에 조건을 만족하지 못함"

        time.sleep(0.02)


# ===== API 프로세스 =====

@contextmanager
def running_api(output=subprocess.DEVNULL):

    with socket.socket() as probe:

        probe.bind(("127.0.0.1", 0))

        port = probe.getsockname()[1]

    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env={**os.environ, "API_DB_POOL_SIZE": "1"},
        stdout=output, stderr=output,
    )

    def ready():

        assert process.poll() is None, "API가 시작하지 못함"

        try:
            return request(port, "GET", "/health")[0] == 200
        except OSError:
            return False

    try:

        wait_until(ready, 15)

        yield port

    finally:

        process.terminate()

        process.wait(timeout=10)


def request(
    port, method, path, body=None, key=None, authorization=None, extra=None
):

    headers = {"Content-Type": "application/json", **(extra or {})}

    if key is not None:
        authorization = f"Bearer {key}"

    if authorization is not None:
        headers["Authorization"] = authorization

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)

    try:

        conn.request(
            method, path, None if body is None else json.dumps(body), headers
        )

        response = conn.getresponse()

        return response.status, response.headers, response.read().decode()

    finally:
        conn.close()
