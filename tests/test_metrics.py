import json
import signal
import subprocess
import sys
import time

import psycopg
import pytest

from app import metrics
from app.runtime.registry import TOOL_REGISTRY
from app.storage.approval_repository import approve_approval, reject_approval
from app.storage import database
from app.storage.database import (
    close_pool,
    get_connection,
    open_pool,
    pooled_connection,
)
from app.storage.job_repository import claim_job, recover_expired_jobs
from app.storage.run_repository import create_run, get_run
from app.worker import process_job

from conftest import ROOT, expire_lease, query, request_ticket_approval, work_once


def read_events(capsys, name=None):

    events, _ = metrics.parse_lines(capsys.readouterr().err.splitlines())

    return [e for e in events if name is None or e["event"] == name]


def execute(sql):

    with get_connection() as conn:

        conn.execute(sql)


# 과거에 만들어져 오래 실행되거나 승인을 기다린 작업으로 바꾼다.
def make_job_old():

    execute(
        """
        UPDATE jobs
        SET created_at = NOW() - INTERVAL '100 seconds',
            available_at = NOW() - INTERVAL '100 seconds',
            updated_at = NOW() - INTERVAL '100 seconds'
        """
    )


# 이미 저장된 시각을 5초 앞당긴다. 갱신되지 않은 시각은 105초 전이 된다.
def wait_five_seconds():

    execute(
        """
        UPDATE jobs
        SET available_at = available_at - INTERVAL '5 seconds',
            updated_at = updated_at - INTERVAL '5 seconds'
        """
    )


# ===== C1. 대기 시간 =====

@pytest.mark.parametrize("path", ["new", "approved", "recovered"])
def test_wait_time_starts_when_job_is_queued(db, capsys, path):

    if path == "new":

        create_run("order")

    elif path == "approved":

        _, approval = request_ticket_approval()

        make_job_old()

        approve_approval(approval["id"], "tester")

    else:

        create_run("order")

        claim_job("worker-crash")

        make_job_old()

        expire_lease()

        assert recover_expired_jobs() == 1

    wait_five_seconds()

    capsys.readouterr()

    assert claim_job("worker") is not None

    [event] = read_events(capsys, "job_claimed")

    assert 5 <= event["wait_seconds"] < 8


def test_empty_queue_records_nothing(db, capsys):

    assert work_once() is None

    assert read_events(capsys) == []


# ===== C2. 처리 시간 =====

def slow_tool(service):

    time.sleep(0.3)

    return ["ERROR: External API timeout"]


def test_processing_time_includes_tool_execution(db, capsys, monkeypatch):

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", slow_tool)

    run_id = create_run("order")["id"]

    work_once()

    [event] = read_events(capsys, "job_finished")

    assert event["outcome"] == "completed"

    assert event["run_id"] == str(run_id)

    assert 0.3 <= event["processing_seconds"] < 3


# 결과가 저장되지 않은 시도는 완료로 세지 않는다.
def test_unsaved_result_is_not_completed(db, capsys, monkeypatch):

    # 답변 저장과 재시도 예약이 모두 실패한 경우
    def broken(*args, **kwargs):

        raise psycopg.OperationalError("secret-host unreachable")

    monkeypatch.setattr("app.runtime.agent.save_step", broken)

    monkeypatch.setattr("app.worker.retry_job", broken)

    create_run("order")

    with pytest.raises(psycopg.OperationalError):
        work_once()

    output = capsys.readouterr().err

    events, _ = metrics.parse_lines(output.splitlines())

    assert events[-1]["outcome"] == "not_saved"

    assert events[-1]["error_type"] == "OperationalError"

    # 오류 원문은 이벤트에 남기지 않는다.
    assert "secret-host" not in output

    summary = metrics.summarize(events)

    assert summary["completed_runs"] == 0

    assert summary["processing"] is None


# 측정 기록에 실패해도 작업은 완료한다.
class BrokenStream:

    def write(self, text):

        raise OSError("disk full")

    def flush(self):

        raise OSError("disk full")


# stderr를 닫고(2>&-) 실행하면 sys.stderr가 None이 된다.
@pytest.mark.parametrize("stream", [None, BrokenStream()])
def test_job_completes_when_events_cannot_be_written(db, monkeypatch, stream):

    run_id = create_run("order")["id"]

    with monkeypatch.context() as patch:

        patch.setattr(sys, "stderr", stream)

        work_once()

    assert get_run(run_id)["status"] == "COMPLETED"


# 소유권을 잃은 시도는 완료도 실패도 아니며 처리 시간에서 제외한다.
def test_lost_lease_is_neither_completed_nor_failed(db, capsys, monkeypatch):

    run_id = create_run("order")["id"]

    slow_job = claim_job("worker-slow")

    next_jobs = []

    # 도구를 실행하는 동안 다른 Worker가 작업을 가져간다.
    def stolen_tool(service):

        expire_lease()

        recover_expired_jobs()

        next_jobs.append(claim_job("worker-next"))

        return ["ERROR: External API timeout"]

    with monkeypatch.context() as patch:

        patch.setitem(TOOL_REGISTRY["search_logs"], "function", stolen_tool)

        process_job(slow_job)

    process_job(next_jobs[0])

    assert get_run(run_id)["status"] == "COMPLETED"

    summary = metrics.summarize(read_events(capsys))

    assert summary["outcomes"] == {"lease_lost": 1, "completed": 1}

    assert (summary["completed_runs"], summary["failed_runs"]) == (1, 0)

    assert summary["processing"]["count"] == 1


# ===== C3. 실패율 =====

def test_failure_rate_matches_database(db, capsys):

    _, approval = request_ticket_approval()

    reject_approval(approval["id"], "tester", "not needed")

    for service in ("order", "order", "order", "unknown"):

        create_run(service)

        work_once()

    summary = metrics.summarize(read_events(capsys))

    rows = query("SELECT status, COUNT(*) AS n FROM runs GROUP BY status")

    assert {r["status"]: r["n"] for r in rows} == {
        "COMPLETED": 3,
        "FAILED": 1,
        "CANCELLED": 1,
    }

    assert (summary["completed_runs"], summary["failed_runs"]) == (3, 1)

    assert summary["failure_rate"] == 0.25


# ===== C4. Lease 만료 =====

def test_three_expirations_count_as_one_failed_run(db, capsys):

    run_id = create_run("order")["id"]

    for _ in range(3):

        assert claim_job("worker-crash") is not None

        expire_lease()

        recover_expired_jobs()

    assert get_run(run_id)["status"] == "FAILED"

    summary = metrics.summarize(read_events(capsys))

    assert summary["lease_expirations"] == 3

    assert (summary["completed_runs"], summary["failed_runs"]) == (0, 1)


# 한 번 만료됐어도 다른 Worker가 완료하면 실패가 아니다.
def test_recovered_run_is_not_a_failure(db, capsys):

    create_run("order")

    claim_job("worker-crash")

    expire_lease()

    work_once("worker-b")

    summary = metrics.summarize(read_events(capsys))

    assert summary["lease_expirations"] == 1

    assert (summary["completed_runs"], summary["failed_runs"]) == (1, 0)


# ===== C5. DB 연결 수 =====

def test_connection_counts(db, capsys, monkeypatch):

    monkeypatch.setenv("APPROVAL_LAB", "0")

    # 풀의 첫 연결은 측정 전에 연다.
    close_pool()

    open_pool(1)

    with pooled_connection():
        pass

    with metrics.open_sampler() as sampler:

        # 앞선 연결의 종료와 통계 반영을 기다린다.
        time.sleep(1)

        opened = [get_connection() for _ in range(5)]

        try:
            first = metrics.sample(sampler)
        finally:
            for conn in opened:
                conn.close()

        # 풀 1 + 직접 연결 5
        assert first["connections"] == 6

        time.sleep(1)

        before = metrics.sample(sampler)

        database._pool.pop_stats()

        create_run("payment")

        work_once()

        time.sleep(1)

        after = metrics.sample(sampler)

    # 접수 1 + 만료 검사 1 + 획득부터 완료까지 6
    assert database._pool.get_stats()["requests_num"] == 8

    # 8번 모두 이미 열린 연결을 재사용한다.
    assert after["sessions"] == before["sessions"]

    assert after["connections"] == 1


# ===== C6. 오류 메시지 =====

def fail_with(error):

    def tool(service):

        raise error

    return tool


@pytest.mark.parametrize("function, message, error_type", [
    (fail_with(TimeoutError()), "TimeoutError", "TimeoutError"),
    (fail_with(RuntimeError("tool broke")), "tool broke", "RuntimeError"),
])
def test_error_message_is_never_empty(
    db, capsys, monkeypatch, function, message, error_type
):

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", function)

    run_id = create_run("order")["id"]

    work_once()

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == ("FAILED", message)

    [event] = read_events(capsys, "job_finished")

    assert (event["outcome"], event["error_type"]) == ("failed", error_type)


# ===== C7. 집계 =====

def test_report_skips_invalid_lines(tmp_path, capsys):

    valid = {
        "event": "job_claimed",
        "wait_seconds": 1.5,
    }

    log = tmp_path / "worker.jsonl"

    log.write_text("\n".join([
        json.dumps(valid),
        "Traceback (most recent call last):",
        "123",
        '{"event": "job_claimed"}',
        '{"event": "job_claimed", "wait_seconds": "x"}',
        '{"event": ["job_claimed"]}',
        '{"event": "job_cla',
        "",
    ]))

    metrics.main(["report", str(log)])

    output = capsys.readouterr().out

    assert "1.500" in output

    assert "실패율: N/A" in output

    assert "건너뛴 줄: 6" in output


def test_percentiles_use_observed_values():

    stats = metrics.describe([float(n) for n in range(100, 0, -1)])

    assert stats == {"count": 100, "p50": 50.0, "p95": 95.0, "max": 100.0}

    assert metrics.describe([]) is None


def sample_event(sampler_id, connections, sessions):

    return {
        "event": "db_connections",
        "sampler_id": sampler_id,
        "connections": connections,
        "max_connections": 100,
        "sessions": sessions,
    }


# 수집을 여러 번 나눠 실행하면 수집하지 않은 구간은 더하지 않는다.
def test_new_connections_are_summed_per_sampler():

    summary = metrics.summarize([
        sample_event("a", 2, 100),
        sample_event("a", 7, 110),
        sample_event("b", 1, 500),
        sample_event("b", 3, 505),
    ])

    assert summary["db"] == {
        "samples": 4,
        "peak": 7,
        "limit": 100,
        "new": 15,
    }


# ===== 끝낼 때 마지막 표본 =====

# 첫 표본과 종료 사이에 열린 연결도 기록해야 한다.
@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
def test_sampler_records_last_sample_when_stopped(db, stop_signal):

    # 주기가 길어 두 번째 정기 표본은 나오지 않는다.
    process = subprocess.Popen(
        [sys.executable, "-m", "app.metrics", "sample", "--interval", "60"],
        cwd=ROOT,
        stderr=subprocess.PIPE,
        text=True,
    )

    opened = []

    try:

        lines = [process.stderr.readline()]

        while "db_connections" not in lines[-1]:

            assert lines[-1], "수집기가 표본 없이 종료됨"

            lines.append(process.stderr.readline())

        time.sleep(0.5)

        opened = [get_connection() for _ in range(3)]

        process.send_signal(stop_signal)

        _, rest = process.communicate(timeout=10)

    finally:

        process.kill()

        for conn in opened:
            conn.close()

    events, skipped = metrics.parse_lines(lines + rest.splitlines())

    samples = [e for e in events if e["event"] == "db_connections"]

    assert process.returncode == 0

    assert skipped == 0

    assert len(samples) == 2

    assert samples[-1]["connections"] - samples[0]["connections"] == 3


# ===== 대기 중인 Job 수 =====

def test_queued_jobs_match_database(db, capsys):

    for _ in range(3):
        create_run("order")

    with metrics.open_sampler() as sampler:

        metrics.record_sample(sampler, "s")

        claim_job("worker")

        metrics.record_sample(sampler, "s")

    events = read_events(capsys)

    counts = [
        e["queued_jobs"] for e in events if e["event"] == "job_queue"
    ]

    [row] = query("SELECT COUNT(*) AS n FROM jobs WHERE status = 'QUEUED'")

    assert counts == [3, 2]

    assert counts[-1] == row["n"]

    summary = metrics.summarize(events)

    assert summary["queue"] == {"peak": 3, "last": 2}

    assert "대기 중인 Job: 마지막 2건 · 최대 3건" in (
        metrics.format_report(summary, 0)
    )


# 대기 Job 수를 기록하기 전의 로그도 읽는다.
def test_old_logs_have_no_queue_size():

    events, skipped = metrics.parse_lines(
        [json.dumps(sample_event("a", 2, 100))]
    )

    assert skipped == 0

    summary = metrics.summarize(events)

    assert summary["queue"] is None

    assert "대기 중인 Job: N/A" in metrics.format_report(summary, 0)
