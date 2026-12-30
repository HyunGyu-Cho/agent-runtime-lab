import threading
import time

import pytest

from app.runtime import agent
from app.storage.database import get_connection
from app.storage.job_repository import claim_job, recover_expired_jobs
from app.storage.run_repository import create_run, get_run
from app.storage.step_repository import JobOwnershipLostError, save_step

from conftest import expire_lease, query, work_once


# except Exception에 잡히지 않아 Worker가 바로 죽은 것과 같다.
class Killed(BaseException):
    pass


def get_job():

    [job] = query("SELECT * FROM jobs")

    return job


def saved_steps():

    return [
        row["step_number"] for row in
        query("SELECT step_number FROM run_steps ORDER BY step_number")
    ]


# ===== C1. 답변 저장 직후 Worker 종료 =====

def test_saved_answer_is_not_lost_at_the_retry_limit(db, monkeypatch):

    run_id = create_run("order")["id"]

    query("UPDATE jobs SET failure_count = 2 RETURNING id")

    def save_and_die(**kwargs):

        save_step(**kwargs)

        if kwargs["action"]["type"] == "finish":
            raise Killed

    monkeypatch.setattr(agent, "save_step", save_and_die)

    with pytest.raises(Killed):
        work_once()

    # Worker가 죽었으므로 끝나지 않은 Job은 Lease가 만료된다.
    expire_lease()

    recover_expired_jobs()

    run = get_run(run_id)

    assert (run["status"], get_job()["status"]) == ("COMPLETED", "COMPLETED")

    assert run["result"].startswith("[Incident Report]")

    assert saved_steps() == [1, 2, 3]


# ===== C2. 답변 저장 도중 연결 끊김 =====

def test_answer_and_completion_are_saved_together(db, monkeypatch):

    run_id = create_run("order")["id"]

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

    # 단계를 넣은 뒤 runs 행에서 멈추게 하고 그 연결을 끊는다.
    def blocked_save(**kwargs):

        if kwargs["action"]["type"] == "finish":

            blocker.execute(
                "SELECT 1 FROM runs WHERE id = %s FOR UPDATE", (run_id,)
            )

            thread.start()

        return save_step(**kwargs)

    monkeypatch.setattr(agent, "save_step", blocked_save)

    work_once()

    thread.join()

    blocker.close()

    assert len(killed) == 1

    run = get_run(run_id)

    # 답변도 완료 상태도 남지 않고, Lease를 기다리지 않고 재시도한다.
    assert (run["status"], run["result"]) == ("QUEUED", None)

    assert get_job()["status"] == "QUEUED"

    assert saved_steps() == [1, 2]

    monkeypatch.setattr(agent, "save_step", save_step)

    query("UPDATE jobs SET available_at = NOW() RETURNING id")

    work_once()

    assert get_run(run_id)["status"] == "COMPLETED"

    assert saved_steps() == [1, 2, 3]


# ===== C3. 소유권을 잃은 Worker =====

def test_old_owner_cannot_finish_the_run(db):

    run_id = create_run("order")["id"]

    old = claim_job("worker-a")

    expire_lease()

    recover_expired_jobs()

    claim_job("worker-b")

    with pytest.raises(JobOwnershipLostError):

        save_step(
            job=old, step_number=1,
            action={"type": "finish", "answer": "late"},
            result="late", context={}, used_tokens=0,
        )

    run = get_run(run_id)

    job = get_job()

    assert (run["status"], run["result"]) == ("RUNNING", None)

    assert (job["status"], job["worker_id"]) == ("RUNNING", "worker-b")

    assert saved_steps() == []


# ===== C4. 이전 버전이 답변만 저장한 Run =====

def test_answer_saved_by_the_old_version_is_completed(db):

    run_id = create_run("order")["id"]

    work_once()

    answer = get_run(run_id)["result"]

    query(
        "UPDATE runs SET status = 'QUEUED', result = NULL RETURNING id"
    )

    query("UPDATE jobs SET status = 'QUEUED' RETURNING id")

    assert work_once() is not None

    run = get_run(run_id)

    assert (run["status"], run["result"]) == ("COMPLETED", answer)

    assert get_job()["status"] == "COMPLETED"

    assert saved_steps() == [1, 2, 3]


# ===== C5. 완료 직후 Heartbeat =====

def test_heartbeat_after_completion_is_not_a_lost_lease(
    db, monkeypatch, capsys
):

    create_run("order")

    def slow_return(**kwargs):

        saved = save_step(**kwargs)

        # 완료된 Job의 Lease를 연장하려다 실패할 때까지 기다린다.
        if kwargs["action"]["type"] == "finish":
            time.sleep(0.5)

        return saved

    monkeypatch.setattr(agent, "save_step", slow_return)

    monkeypatch.setattr("app.worker.HEARTBEAT_INTERVAL", 0.1)

    work_once()

    output = capsys.readouterr()

    assert "[HEARTBEAT] Lease lost" in output.out

    assert '"outcome": "completed"' in output.err
