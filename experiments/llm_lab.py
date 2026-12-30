"""전용 DB에서 실제 LLM으로 Run을 하나씩 실행해 성공률과 사용량을 잰다.

uv run python -m experiments.load_lab setup
uv run python -m experiments.llm_lab basic
uv run python -m experiments.llm_lab approval
uv run python -m experiments.llm_lab crash
uv run python -m experiments.load_lab drop

기본은 로컬 Ollama다. OpenAI는 요금이 들어 --allow-openai를 함께 써야 한다.
"""

import argparse
import json
import statistics
import sys
import time

from contextlib import contextmanager

# 불러오면 접속 DB가 실험 DB로 바뀐다. app보다 먼저 불러온다.
from experiments import load_lab

from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import create_run, get_run
from experiments.recovery_check import load_runs


RUN_TIMEOUT = 900

ROOT_CAUSE = {
    "payment": "database connection timeout",
    "order": "external api timeout",
}


def read_calls(log_dir) -> list[dict]:

    return [
        event
        for path in sorted(log_dir.glob("worker-*.jsonl"))
        for line in path.read_text().splitlines()
        if line.startswith("{")
        and (event := json.loads(line))["event"] == "llm_call"
    ]


@contextmanager
def worker(args, log_dir, name: str, **extra):

    load_lab.check_target()

    # Worker를 다시 켜도 한도가 처음부터 시작하지 않게 남은 금액만 준다.
    left = args.cost_limit - sum(c["cost_usd"] for c in read_calls(log_dir))

    env = load_lab.child_env(
        LLM_PROVIDER=args.provider,
        LLM_COST_LIMIT_USD=str(left),
        PYTHONUNBUFFERED="1",
    )

    # child_env가 CRASH_AFTER_STEP을 지우므로 뒤에 더한다.
    env.update(extra)

    process = load_lab.spawn(["-m", "app.worker"], name, log_dir, env)

    try:
        yield process
    finally:
        load_lab.stop_all([process])


def wait_for(run_id, statuses: tuple, process) -> str:

    deadline = time.monotonic() + RUN_TIMEOUT

    while time.monotonic() < deadline:

        status = get_run(run_id)["status"]

        if status in statuses:
            return status

        if process.poll() is not None:
            sys.exit(f"중단: Worker가 종료됐습니다 ({process.returncode})")

        time.sleep(0.3)

    sys.exit(f"중단: {RUN_TIMEOUT}초 안에 끝나지 않았습니다")


DONE = ("COMPLETED", "FAILED", "CANCELLED")


def count_tickets() -> int:

    with get_connection() as conn:

        return conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]


# 비용 한도에 닿으면 남은 Run을 시작하지 않는다.
def over_budget(run_id) -> bool:

    return "cost budget" in (get_run(run_id)["error_message"] or "")


def run_basic(args, log_dir) -> dict:

    with worker(args, log_dir, "worker-0", APPROVAL_LAB="0") as process:

        for number in range(args.count * 2):

            run_id = create_run(("payment", "order")[number % 2])["id"]

            print(number + 1, wait_for(run_id, DONE, process), flush=True)

            if over_budget(run_id):
                break

    return {}


def run_approval(args, log_dir) -> dict:

    early = 0

    with worker(args, log_dir, "worker-0", APPROVAL_LAB="1") as process:

        for number in range(args.count):

            before = count_tickets()

            run_id = create_run("payment")["id"]

            status = wait_for(run_id, ("WAITING_APPROVAL", *DONE), process)

            early += count_tickets() - before

            if status == "WAITING_APPROVAL":

                with get_connection() as conn:

                    [approval_id] = conn.execute(
                        "SELECT id FROM approvals WHERE run_id = %s",
                        (run_id,),
                    ).fetchone()

                approve_approval(approval_id, "llm-lab")

                status = wait_for(run_id, DONE, process)

            print(number + 1, status, flush=True)

            if over_budget(run_id):
                break

    return {"tickets_before_approval": early}


def run_crash(args, log_dir) -> dict:

    run_ids, crashed = [], 0

    for number in range(args.count):

        with worker(
            args, log_dir, f"worker-crash-{number}",
            APPROVAL_LAB="0", CRASH_AFTER_STEP="2",
        ) as process:

            run_id = create_run(("payment", "order")[number % 2])["id"]

            run_ids.append(run_id)

            deadline = time.monotonic() + RUN_TIMEOUT

            # 2단계 전에 실패한 Run이면 Worker가 스스로 종료하지 않는다.
            while (
                process.poll() is None
                and get_run(run_id)["status"] not in DONE
                and time.monotonic() < deadline
            ):
                time.sleep(0.3)

        run = get_run(run_id)

        crashed += (run["status"], run["current_step"]) == ("RUNNING", 2)

        print(number + 1, "crashed after step", run["current_step"], flush=True)

    with worker(args, log_dir, "worker-recover", APPROVAL_LAB="0") as process:

        for run_id in run_ids:

            print(wait_for(run_id, DONE, process), flush=True)

    return {"crashed_after_step_2": crashed}


# DB와 LLM 호출 로그를 합쳐 Run마다 결과를 만든다.
def summarize(log_dir, ticket: bool) -> dict:

    calls = read_calls(log_dir)

    with get_connection() as conn:

        rows = load_runs(conn)

        saved = dict(conn.execute(
            "SELECT id::text, ARRAY[result, used_tokens::text] FROM runs"
        ).fetchall())

    runs = []

    for row in rows:

        result, used_tokens = saved[row["id"]]

        own = [c for c in calls if c["run_id"] == row["id"]]

        expected = [
            "search_logs", "get_runbook",
            *(["create_ticket"] if ticket else []), "finish",
        ]

        runs.append({
            "id": row["id"],
            "service": row["service"],
            "status": row["status"],
            "error": row["error_message"],
            "steps": row["steps"],
            "expected_order": row["steps"] == expected,
            "root_cause": ROOT_CAUSE[row["service"]] in (result or "").lower(),
            "tickets": row["tickets"],
            "approvals": row["approvals"],
            "failure_count": row["failure_count"],
            "used_tokens": int(used_tokens),
            "called_steps": [c["step"] for c in own],
            "result": result,
        })

    seconds = [c["seconds"] for c in calls]

    return {
        "runs": len(runs),
        "completed": sum(r["status"] == "COMPLETED" for r in runs),
        "passed": sum(
            r["status"] == "COMPLETED" and r["root_cause"] for r in runs
        ),
        "expected_order": sum(r["expected_order"] for r in runs),
        "one_ticket_each": sum(r["tickets"] == 1 for r in runs),
        "repeated_llm_steps": sum(
            len(set(r["called_steps"])) < len(r["called_steps"]) for r in runs
        ),
        "calls": len(calls),
        "input_tokens": sum(c["input_tokens"] for c in calls),
        "output_tokens": sum(c["output_tokens"] for c in calls),
        "cost_usd": round(sum(c["cost_usd"] for c in calls), 6),
        "seconds_median": statistics.median(seconds) if seconds else None,
        "seconds_max": max(seconds, default=None),
        "details": runs,
    }


STAGES = {"basic": run_basic, "approval": run_approval, "crash": run_crash}


def main() -> None:

    parser = argparse.ArgumentParser()

    parser.add_argument("stage", choices=STAGES)
    parser.add_argument("--count", type=int)
    parser.add_argument(
        "--provider", choices=("ollama", "openai"), default="ollama"
    )
    parser.add_argument("--allow-openai", action="store_true")
    parser.add_argument("--cost-limit", type=float, default=1.0)

    args = parser.parse_args()

    if args.provider == "openai" and not args.allow_openai:
        sys.exit("중단: OpenAI는 요금이 듭니다. --allow-openai가 필요합니다")

    args.count = args.count or (5 if args.stage == "crash" else 10)

    load_lab.reset(0)

    log_dir = load_lab.new_log_dir(f"llm-{args.stage}")

    extra = STAGES[args.stage](args, log_dir)

    record = {
        "stage": args.stage, "provider": args.provider, **extra,
        **summarize(log_dir, ticket=args.stage == "approval"),
    }

    load_lab.save(log_dir, record)

    print(log_dir)


if __name__ == "__main__":
    main()
