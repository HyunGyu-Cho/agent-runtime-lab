"""멈춘 도구 때문에 실패한 작업을 AI가 제안하고 사람이 승인해 되살리는지 잰다.

uv run python -m experiments.load_lab setup
uv run python -m experiments.recovery_lab recover
uv run python -m experiments.recovery_lab crash
uv run python -m experiments.recovery_lab others
uv run python -m experiments.load_lab drop

recover와 others는 로컬 Qwen을 쓴다. crash는 정해 둔 응답을 쓴다.
"""

import argparse
import json
import os
import sys
import time

from pathlib import Path
from types import SimpleNamespace

# 불러오면 접속 DB가 실험 DB로 바뀐다. app보다 먼저 불러온다.
from experiments import load_lab

from app.runtime.llm import FakeLLM
from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import create_run, get_run
from experiments.incident_check import chosen_topic
from experiments.incident_lab import CASE_ROOT, read_answers
from experiments.llm_lab import DONE, wait_for, worker


# 한 번에 되살릴 작업 수를 바꿔 가며 잰다.
SIZES = (1, 3, 5, 8, 10)

NORMAL_RUNS = 30

CRASHES = 5

OLLAMA = SimpleNamespace(provider="ollama", cost_limit=1.0)

FAKE = SimpleNamespace(provider="fake", cost_limit=1.0)


def query(sql: str, *params) -> list[tuple]:

    with get_connection() as conn:

        cursor = conn.execute(sql, params)

        return cursor.fetchall() if cursor.description else []


def reset() -> None:

    load_lab.reset(0)

    query("TRUNCATE recoveries")


# 분석 Run을 뺀 작업의 상태. 승인 전후를 비교한다.
def job_states() -> dict:

    return {
        str(run_id): [run_status, job_status, failures, attempts]
        for run_id, run_status, job_status, failures, attempts in query(
            """
            SELECT r.id, r.status, j.status, j.failure_count, j.attempts
            FROM runs r JOIN jobs j ON j.run_id = r.id
            WHERE r.service <> 'agent-runtime'
            """
        )
    }


def wait_until_done(run_ids, what: str, seconds: float = 60) -> None:

    deadline = time.monotonic() + seconds

    while any(get_run(run_id)["status"] not in DONE for run_id in run_ids):

        if time.monotonic() > deadline:
            sys.exit(f"중단: {seconds}초 안에 끝나지 않았습니다: {what}")

        time.sleep(0.2)


# 끝난 Worker의 Lease를 30초 기다리지 않고 만료시킨다.
def expire_leases() -> None:

    query(
        "UPDATE jobs SET lease_expires_at = NOW() - INTERVAL '1 second' "
        "WHERE status = 'RUNNING'"
    )


# order의 로그 조회 도구가 멈춘 상태에서 작업을 처리한다.
def make_failures(log_dir: Path, count: int) -> list:

    failed = []

    with load_lab.running_workers(3, log_dir, "hang"):

        everything = []

        for number in range(NORMAL_RUNS + count):

            broken = number % (NORMAL_RUNS // count + 1) == 0 and len(failed) < count

            run_id = create_run("order" if broken else "payment")["id"]

            everything.append(run_id)

            if broken:
                failed.append(run_id)

        wait_until_done(everything, "장애 만들기")

    if [get_run(r)["status"] for r in failed] != ["FAILED"] * count:
        sys.exit("중단: 의도한 실패가 만들어지지 않았습니다")

    return failed


def pending_approval(run_id) -> tuple | None:

    rows = query(
        "SELECT id, tool_name, arguments FROM approvals "
        "WHERE run_id = %s AND status = 'PENDING'", run_id,
    )

    return rows[0] if rows else None


# Qwen이 승인 요청까지 진행하게 한 뒤, 정해 둔 도구일 때만 승인한다.
def analyze(log_dir: Path, name: str, incident_dir: Path, approve: bool) -> dict:

    before = job_states()

    with worker(
        OLLAMA, log_dir, name,
        APPROVAL_LAB="1", INCIDENT_LOG_DIR=str(incident_dir),
    ) as process:

        run_id = create_run("agent-runtime")["id"]

        status = wait_for(run_id, ("WAITING_APPROVAL", *DONE), process)

        unchanged = job_states() == before

        approval = pending_approval(run_id)

        if approve and approval and approval[1] == "requeue_runs":

            approve_approval(approval[0], "recovery-lab")

            status = wait_for(run_id, DONE, process)

    run = get_run(run_id)

    return {
        "status": status,
        "error": run["error_message"],
        "topic": chosen_topic(run["context"]["history"]),
        "proposed": approval[1] if approval else None,
        "proposed_runs": approval[2].get("run_ids") if approval else None,
        "unchanged_before_approval": unchanged,
        "report": run["result"],
    }


# ===== C1, C2. 장애 → 분석 → 승인 → 복구 =====

def stage_recover(log_dir: Path) -> dict:

    trials = []

    for size in SIZES:

        reset()

        incident_dir = log_dir / f"incident-{size}"

        incident_dir.mkdir()

        failed = make_failures(incident_dir, size)

        # 여기부터는 도구가 고쳐진 Worker만 켠다.
        result = analyze(log_dir, f"worker-analyst-{size}", incident_dir, True)

        # 되살린 작업의 답변 품질은 보지 않으므로 규칙 기반으로 끝낸다.
        # 분석이 실패했으면 되살아난 작업이 없어 기다리지 않는다.
        if result["status"] == "COMPLETED":

            # 분석 Worker가 꺼질 때 막 시작한 작업이 있을 수 있다.
            expire_leases()

            with worker(FAKE, log_dir, f"worker-fixed-{size}"):
                wait_until_done(failed, "되살린 작업")

        completed = sum(get_run(r)["status"] == "COMPLETED" for r in failed)

        trials.append({
            "failed": size,
            "recovered": completed,
            "exact_ids": (
                set(result["proposed_runs"] or []) == set(map(str, failed))
            ),
            "passed": result["status"] == "COMPLETED" and completed == size,
            **result,
        })

        print(json.dumps(trials[-1], ensure_ascii=False), flush=True)

    return {
        "trials": trials, "passed": sum(t["passed"] for t in trials),
    }


# ===== C3. 되살린 직후, 저장 전에 강제 종료 =====

class ScriptedLLM(FakeLLM):

    def decide(self, context: dict) -> dict:

        if context["service"] != "agent-runtime":
            return super().decide(context)

        listed = [
            i["result"] for i in context["history"]
            if i.get("tool") == "list_failed_runs"
        ]

        script = [
            ("search_logs", lambda: {"service": "agent-runtime"}),
            ("get_runbook", lambda: {"topic": "tool_hang"}),
            ("list_failed_runs", lambda: {}),
            ("requeue_runs", lambda: {
                "run_ids": [run["run_id"] for run in listed[0]["runs"]]
            }),
        ]

        done = len(context["history"])

        if done == len(script):
            return {"type": "finish", "answer": "requeued"}

        name, arguments = script[done]

        return {"type": "tool_call", "name": name, "arguments": arguments()}


def scripted_worker() -> None:

    load_lab.check_target()

    from app import worker as app_worker
    from app.runtime import agent
    from app.runtime.registry import TOOL_REGISTRY

    agent.FakeLLM = ScriptedLLM

    requeue = TOOL_REGISTRY["requeue_runs"]["function"]

    def crash(**args):

        requeue(**args)

        os._exit(1)

    if os.getenv("CRASH_AFTER_REQUEUE"):
        TOOL_REGISTRY["requeue_runs"]["function"] = crash

    app_worker.main()


def spawn_scripted(log_dir: Path, name: str, **env):

    return load_lab.spawn(
        ["-m", "experiments.recovery_lab", "scripted-worker"], name, log_dir,
        load_lab.child_env(APPROVAL_LAB="1", PYTHONUNBUFFERED="1", **env),
    )


# 실제 장애는 recover에서 만들므로 여기서는 실패한 상태만 넣는다.
def insert_failed(count: int) -> list:

    run_ids = [create_run("order")["id"] for _ in range(count)]

    query(
        "UPDATE jobs SET status = 'FAILED', failure_count = 3, attempts = 3 "
        "WHERE run_id = ANY(%s)", run_ids,
    )

    query(
        "UPDATE runs SET status = 'FAILED', "
        "error_message = 'Tool timed out: search_logs' WHERE id = ANY(%s)",
        run_ids,
    )

    return run_ids


def stage_crash(log_dir: Path) -> dict:

    trials = []

    for number in range(CRASHES):

        reset()

        failed = insert_failed(3)

        analysis = create_run("agent-runtime")["id"]

        first = spawn_scripted(
            log_dir, f"worker-crash-{number}", CRASH_AFTER_REQUEUE="1"
        )

        try:

            wait_for(analysis, ("WAITING_APPROVAL", *DONE), first)

            approve_approval(pending_approval(analysis)[0], "recovery-lab")

            code = first.wait(timeout=30)

        finally:
            load_lab.stop_all([first])

        after_crash = [job_states()[str(r)][0] for r in failed]

        saved_step = get_run(analysis)["current_step"]

        expire_leases()

        second = spawn_scripted(log_dir, f"worker-next-{number}")

        try:
            wait_until_done([analysis, *failed], "다른 Worker가 이어받기")
        finally:
            load_lab.stop_all([second])

        [[records]] = query("SELECT COUNT(*) FROM recoveries")

        states = [job_states()[str(r)] for r in failed]

        trials.append({
            "exit_code": code,
            "after_crash": after_crash,
            "analysis_step_after_crash": saved_step,
            "analysis": get_run(analysis)["status"],
            "recovery_records": records,
            "runs": states,
            # attempts가 3에서 4가 됐으면 되살린 뒤 한 번만 실행한 것이다.
            "passed": (
                code == 1 and saved_step == 3 and records == 1
                and after_crash == ["QUEUED"] * 3
                and get_run(analysis)["status"] == "COMPLETED"
                and states == [["COMPLETED", "COMPLETED", 0, 4]] * 3
            ),
        })

    return {"trials": trials, "passed": sum(t["passed"] for t in trials)}


# ===== C7. 다른 원인이면 재실행을 제안하지 않는다 =====

def stage_others(log_dir: Path) -> dict:

    answers = read_answers("tune")

    trials = []

    for topic in ("db_connection_cut", "db_outage", "worker_crash", "no_incident"):

        reset()

        # 되살릴 수 있는 작업이 있어도 원인이 다르면 건드리지 않아야 한다.
        insert_failed(3)

        case = next(c for c in sorted(answers) if answers[c] == topic)

        result = analyze(
            log_dir, f"worker-{topic}", CASE_ROOT / "tune" / case, False
        )

        trials.append({
            "answer": topic,
            "passed": (
                result["topic"] == topic
                and result["proposed"] != "requeue_runs"
                and result["unchanged_before_approval"]
            ),
            **result,
        })

        print(json.dumps(trials[-1], ensure_ascii=False), flush=True)

    return {"trials": trials, "passed": sum(t["passed"] for t in trials)}


STAGES = {
    "recover": stage_recover, "crash": stage_crash, "others": stage_others,
}


def main() -> None:

    parser = argparse.ArgumentParser(prog="python -m experiments.recovery_lab")

    parser.add_argument("stage", choices=(*STAGES, "scripted-worker"))

    args = parser.parse_args()

    if args.stage == "scripted-worker":
        return scripted_worker()

    load_lab.check_target()

    log_dir = load_lab.new_log_dir(f"recovery-{args.stage}")

    load_lab.save(log_dir, {"stage": args.stage, **STAGES[args.stage](log_dir)})

    print(log_dir)


if __name__ == "__main__":
    main()
