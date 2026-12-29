import os
import signal
import subprocess
import sys
import time

from pathlib import Path

import pytest

from app.runtime import gateway
from app.runtime.registry import TOOL_REGISTRY
from app.runtime.tool_process import ToolProcess, ToolTimeoutError
from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import create_run, get_run

from conftest import ROOT, query, request_ticket_approval, work_once


# ===== 다른 프로세스로 보내는 도구 =====

def echo(value):

    return value


def get_pid():

    return os.getpid()


def hang(service=None):

    time.sleep(60)


def hang_on_order(service):

    if service == "order":
        hang()

    return ["ERROR: Database connection timeout"]


def hang_once(service):

    marker = Path(os.environ["HANG_MARKER"])

    if not marker.exists():

        marker.touch()

        hang()

    return ["ERROR: Database connection timeout"]


def fail():

    raise ValueError("bad input")


class Unportable(Exception):

    def __init__(self, first, second):

        super().__init__(f"{first} {second}")


def fail_unportable():

    raise Unportable("a", "b")


def return_unportable():

    return lambda: None


def die():

    os._exit(3)


# ===== 공통 =====

# conftest의 대체 실행을 끄고 실제 프로세스를 사용한다.
@pytest.fixture(autouse=True)
def local_tools():

    yield

    gateway.tool_process.stop()


@pytest.fixture
def tools():

    process = ToolProcess()

    yield process

    process.stop()


def is_running(pid):

    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1]
    except (FileNotFoundError, ProcessLookupError):
        return False

    return state.split()[0] != "Z"


# ===== C1. 정상 Job =====

def test_hung_tools_do_not_fail_other_jobs(db, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "0")

    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"], "function", hang_on_order
    )

    # 교체된 프로세스가 이 테스트 모듈을 불러오는 시간까지 포함한다.
    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "timeout_seconds", 1)

    for _ in range(4):

        create_run("order")

        work_once()

        # 재시도가 정상 Job보다 먼저 실행되지 않게 미룬다.
        query(
            "UPDATE jobs SET available_at = NOW() + INTERVAL '1 hour'"
            " RETURNING id"
        )

    normal = [create_run("payment")["id"] for _ in range(3)]

    for _ in normal:
        work_once()

    assert [get_run(r)["status"] for r in normal] == ["COMPLETED"] * 3


# ===== C2. 시간 초과 =====

def test_hung_process_is_replaced(tools):

    first = tools.call(get_pid, {}, 1)

    assert tools.call(get_pid, {}, 1) == first

    with pytest.raises(ToolTimeoutError, match="hang"):
        tools.call(hang, {}, 0.1)

    assert not is_running(first)

    started = time.monotonic()

    assert tools.call(get_pid, {}, 1) != first

    assert time.monotonic() - started < 1


# 늦게 끝난 결과가 다음 호출로 넘어가지 않는다.
def test_late_result_is_not_returned_to_the_next_call(tools):

    tools.call(echo, {"value": "warm"}, 1)

    with pytest.raises(ToolTimeoutError):
        tools.call(slow_echo, {"value": "old"}, 0.05)

    time.sleep(0.2)

    assert tools.call(echo, {"value": "new"}, 1) == "new"


def slow_echo(value):

    time.sleep(0.1)

    return value


# ===== C3. Worker 종료 =====

@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGKILL])
def test_hung_tool_exits_with_the_worker(stop_signal):

    code = (
        "import sys, threading, time\n"
        "sys.path.insert(0, 'tests')\n"
        "from test_tool_process import get_pid, hang\n"
        "from app.runtime.tool_process import tool_process\n"
        "print(tool_process.call(get_pid, {}, 5), flush=True)\n"
        "threading.Timer(0.3, print, ['hung'], {'flush': True}).start()\n"
        "tool_process.call(hang, {}, 60)\n"
    )

    worker = subprocess.Popen(
        [sys.executable, "-c", code], cwd=ROOT,
        stdout=subprocess.PIPE, text=True,
    )

    try:

        pid = int(worker.stdout.readline())

        assert worker.stdout.readline() == "hung\n"

        assert is_running(pid)

        worker.send_signal(stop_signal)

        worker.wait(timeout=5)

        deadline = time.monotonic() + 2

        while is_running(pid):

            assert time.monotonic() < deadline, "도구 프로세스가 남음"

            time.sleep(0.02)

    finally:

        worker.kill()

        worker.wait()

        worker.stdout.close()


# ===== C4. 예외와 비정상 종료 =====

def test_tool_error_keeps_type_and_message(tools):

    pid = tools.call(get_pid, {}, 1)

    with pytest.raises(ValueError, match="bad input"):
        tools.call(fail, {}, 1)

    with pytest.raises(RuntimeError, match="Unportable: a b"):
        tools.call(fail_unportable, {}, 1)

    with pytest.raises(Exception, match="local object"):
        tools.call(return_unportable, {}, 1)

    # 도구 오류로는 프로세스를 바꾸지 않는다.
    assert tools.call(get_pid, {}, 1) == pid


def test_dead_process_is_replaced(tools):

    with pytest.raises(RuntimeError, match="Tool process died"):
        tools.call(die, {}, 1)

    assert tools.call(echo, {"value": 1}, 1) == 1

    # 호출 사이에 죽은 경우
    tools.process.kill()

    tools.process.join()

    assert tools.call(echo, {"value": 2}, 1) == 2


# ===== C5. 재시도 =====

def make_due():

    query("UPDATE jobs SET available_at = NOW() RETURNING id")


def test_job_completes_when_the_tool_hangs_once(db, monkeypatch, tmp_path):

    monkeypatch.setenv("APPROVAL_LAB", "0")

    monkeypatch.setenv("HANG_MARKER", str(tmp_path / "hung"))

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", hang_once)

    # 교체된 프로세스가 이 테스트 모듈을 불러오는 시간까지 포함한다.
    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "timeout_seconds", 1)

    run_id = create_run("payment")["id"]

    work_once()

    assert get_run(run_id)["status"] == "QUEUED"

    make_due()

    work_once()

    assert get_run(run_id)["status"] == "COMPLETED"


def test_job_fails_after_the_tool_hangs_three_times(db, monkeypatch):

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", hang)

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "timeout_seconds", 0.1)

    run_id = create_run("order")["id"]

    for _ in range(3):

        work_once()

        make_due()

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == (
        "FAILED", "Tool timed out: hang"
    )

    assert query("SELECT failure_count FROM jobs") == [{"failure_count": 3}]


# 전체 실행 시간이 부족한 것은 도구 문제가 아니므로 재시도하지 않는다.
def test_deadline_is_not_reported_as_a_tool_timeout(monkeypatch):

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", hang)

    with pytest.raises(TimeoutError, match="Deadline exceeded") as caught:

        gateway.execute_tool(
            {"name": "search_logs", "arguments": {"service": "order"}},
            {
                "user_scopes": ["logs:read"],
                "agent_scopes": ["logs:read"],
                "allowed_services": ["order"],
                "requested_service": "order",
            },
            time.monotonic() + 0.5,
        )

    assert not isinstance(caught.value, ToolTimeoutError)


# ===== C6. 티켓 =====

def test_blocked_ticket_is_not_created_after_the_job_fails(db, monkeypatch):

    # 쿼리 제한(2초)이 없으면 도구가 먼저 시간 초과되는 값
    monkeypatch.setitem(TOOL_REGISTRY["create_ticket"], "timeout_seconds", 3)

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    with get_connection() as blocker:

        blocker.execute("LOCK TABLE tickets IN ACCESS EXCLUSIVE MODE")

        work_once("worker-b")

        assert get_run(run_id)["status"] == "FAILED"

    time.sleep(0.5)

    assert query("SELECT 1 FROM tickets") == []
