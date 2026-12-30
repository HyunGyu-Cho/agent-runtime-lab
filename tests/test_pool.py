import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import psycopg
import pytest

from psycopg_pool import PoolTimeout

from app import worker
from app.runtime.registry import TOOL_REGISTRY
from app.storage.database import (
    close_pool,
    get_connection,
    open_pool,
    pooled_connection,
)
from app.storage.job_repository import claim_job
from app.storage.run_repository import create_run, get_run
from app.storage.step_repository import save_step

from conftest import ROOT, expire_lease, query, work_once


@pytest.fixture
def pool(db):

    close_pool()

    yield open_pool

    close_pool()


def count_runs():

    return query("SELECT COUNT(*) AS n FROM runs")[0]["n"]


# 테스트 DB에 열린 다른 연결 수
def other_backends():

    return query(
        """
        SELECT COUNT(*) AS n FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
        """
    )[0]["n"]


def wait_until(condition, seconds=5):

    deadline = time.monotonic() + seconds

    while not condition():

        assert time.monotonic() < deadline, "시간 안에 조건을 만족하지 못함"

        time.sleep(0.02)


# ===== 연결 끊김 =====

@pytest.mark.parametrize("size, requests", [(1, 1), (8, 1), (8, 40)])
def test_requests_succeed_after_all_idle_connections_are_lost(
    pool, size, requests
):

    pool(size)

    with pooled_connection():
        pass

    wait_until(lambda: other_backends() == size)

    query(
        """
        SELECT pg_terminate_backend(pid) FROM pg_stat_activity
        WHERE datname = current_database() AND pid <> pg_backend_pid()
        """
    )

    wait_until(lambda: other_backends() == 0)

    started = time.monotonic()

    with ThreadPoolExecutor(requests) as executor:
        list(executor.map(create_run, ["payment"] * requests))

    assert time.monotonic() - started < 1

    assert count_runs() == requests


# ===== 풀 고갈 =====

def test_waiting_request_gets_the_returned_connection(pool):

    pool(1)

    with ThreadPoolExecutor(1) as executor:

        with pooled_connection():

            waiting = executor.submit(create_run, "payment")

            time.sleep(0.3)

            assert not waiting.done()

        waiting.result(timeout=1)

    assert count_runs() == 1


def test_exhausted_pool_times_out_without_saving(pool, monkeypatch):

    monkeypatch.setattr("app.storage.database.POOL_TIMEOUT", 0.3)

    pool(1)

    with ThreadPoolExecutor(1) as executor:

        with pooled_connection():

            with pytest.raises(PoolTimeout):
                executor.submit(create_run, "payment").result(timeout=2)

    assert count_runs() == 0

    # 반납된 뒤에는 다시 사용할 수 있다.
    create_run("payment")


# Heartbeat가 연결을 빌리지 못해도 Lease가 남아 있으면 완료한다.
# 그사이 만료됐으면 저장이 거부되고, 다른 Worker가 이어서 끝낸다.
@pytest.mark.parametrize("expired", [False, True])
def test_job_finishes_when_heartbeat_cannot_get_a_connection(
    pool, monkeypatch, capsys, expired
):

    monkeypatch.setattr("app.storage.database.POOL_TIMEOUT", 0.2)

    monkeypatch.setattr(worker, "HEARTBEAT_INTERVAL", 0.1)

    monkeypatch.setenv("APPROVAL_LAB", "0")

    original = TOOL_REGISTRY["search_logs"]["function"]

    def slow_query(service):

        with pooled_connection() as conn:
            conn.execute("SELECT pg_sleep(0.6)")

        if expired:
            expire_lease()

        return original(service)

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", slow_query)

    pool(1)

    run_id = create_run("payment")["id"]

    work_once("worker-a")

    assert "[HEARTBEAT ERROR]" in capsys.readouterr().out

    assert get_run(run_id)["status"] == ("RUNNING" if expired else "COMPLETED")

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", original)

    # 완료된 Job은 다시 실행하지 않는다.
    assert (work_once("worker-b") is not None) == expired

    assert get_run(run_id)["status"] == "COMPLETED"

    steps = query(
        "SELECT step_number FROM run_steps WHERE run_id = %s"
        " ORDER BY step_number", run_id,
    )

    # 중복되거나 빠진 단계가 없다.
    assert [s["step_number"] for s in steps] == [1, 2, 3]


# ===== 트랜잭션 =====

def test_failed_save_is_rolled_back_and_connection_is_clean(pool):

    pool(1)

    create_run("payment")

    job = claim_job("worker")

    # 단계 저장 뒤 Run 갱신에서 충돌한다.
    with pytest.raises(RuntimeError, match="Step update conflict"):

        save_step(
            job=job, step_number=5, action={"type": "finish"},
            result="x", context={}, used_tokens=0,
        )

    with pooled_connection() as conn:

        assert conn.info.transaction_status == (
            psycopg.pq.TransactionStatus.IDLE
        )

        [steps] = conn.execute("SELECT COUNT(*) FROM run_steps").fetchone()

    assert steps == 0


# ===== API =====

@contextmanager
def running_api():

    with socket.socket() as probe:

        probe.bind(("127.0.0.1", 0))

        port = probe.getsockname()[1]

    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.api:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env={**os.environ, "API_DB_POOL_SIZE": "1"},
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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


def request(port, method, path, body=None):

    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)

    try:

        conn.request(
            method, path, body and json.dumps(body),
            {"Content-Type": "application/json"},
        )

        response = conn.getresponse()

        response.read()

        return response.status, response.headers

    finally:
        conn.close()


def test_api_returns_503_only_for_requests_that_were_not_saved(db):

    post = ("POST", "/runs", {"service": "payment"})

    with running_api() as port, ThreadPoolExecutor(1) as executor:

        # runs를 잠가 첫 요청이 하나뿐인 연결을 계속 쓰게 한다.
        with get_connection() as blocker:

            blocker.execute("LOCK TABLE runs IN ACCESS EXCLUSIVE MODE")

            first = executor.submit(request, port, *post)

            wait_until(lambda: query(
                "SELECT 1 FROM pg_locks WHERE NOT granted"
                " AND database = (SELECT oid FROM pg_database"
                "                 WHERE datname = current_database())"
            ))

            started = time.monotonic()

            status, headers = request(port, *post)

            waited = time.monotonic() - started

        assert (status, headers["Retry-After"]) == (503, "1")

        assert 4.5 < waited < 6

        assert first.result(timeout=5)[0] == 202

        assert request(port, *post)[0] == 202

    assert count_runs() == 2


def test_concurrent_requests_share_the_pool(db):

    with running_api() as port, ThreadPoolExecutor(20) as executor:

        results = [
            executor.submit(
                request, port, "POST", "/runs", {"service": "payment"}
            )
            for _ in range(60)
        ]

        peak = 0

        while not all(r.done() for r in results):

            peak = max(peak, other_backends())

        assert {r.result()[0] for r in results} == {202}

    # API 풀은 1개로 띄웠다. 다른 연결은 열리지 않아야 한다.
    assert peak == 1

    assert count_runs() == 60


def test_opening_the_pool_twice_is_rejected(pool):

    pool(1)

    with pytest.raises(RuntimeError, match="already open"):
        pool(1)
