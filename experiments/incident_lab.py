"""일부러 낸 장애의 Worker 로그를 실제 LLM이 분석하게 하고 채점한다.

uv run python -m experiments.load_lab setup
uv run python -m experiments.incident_lab collect
uv run python -m experiments.incident_lab run tune
uv run python -m experiments.incident_lab generate
uv run python -m experiments.incident_lab run eval
uv run python -m experiments.incident_lab approval eval
uv run python -m experiments.load_lab drop

로그는 로컬 Ollama에만 보낸다. eval은 한 번만 채점할 수 있다.
"""

import argparse
import json
import random
import shutil
import subprocess
import sys

from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

# 불러오면 접속 DB가 실험 DB로 바뀐다. app보다 먼저 불러온다.
from experiments import load_lab

from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import create_run, get_run
from experiments.incident_check import TOPICS, grade
from experiments.llm_lab import DONE, count_tickets, wait_for, worker


# 정답은 사례 폴더 밖의 <이름>.answers.json에 둔다.
CASE_ROOT = load_lab.ROOT / "logs" / "incident"

# 요약과 설명을 다듬는 데만 쓴다.
TUNING = {
    "db_connection_cut": ["*-kill", "T-006-before/*-kill"],
    "tool_hang": ["*-hang", "T-007-before/*-hang"],
    "db_outage": ["*-outage", "T-005-before/*-outage"],
    "worker_crash": ["20261230-115803-llm-crash"],
    "no_incident": ["20261229-155551-chaos/1"],
}

# 조정용(Worker 4·8개, 초당 5·10·11·14건, 시드 1~5·99)과 겹치지 않는 조건
EVALUATION = {
    "db_connection_cut": [
        "kill --workers 3 --rate 6 --interval 0.8 --seconds 12",
        "kill --workers 5 --rate 9 --interval 1.5 --seconds 15",
        "kill --workers 6 --rate 12 --interval 0.4 --seconds 10",
        "kill --workers 10 --rate 18 --interval 1 --seconds 12",
    ],
    "tool_hang": [
        "hang --workers 3 --rate 4 --seconds 15",
        "hang --workers 5 --rate 7 --seconds 20",
        "hang --workers 6 --rate 9 --seconds 12",
        "hang --workers 10 --rate 15 --seconds 15",
    ],
    "db_outage": [
        "outage --workers 3 --rate 4 --seconds 8",
        "outage --workers 5 --rate 7 --seconds 12",
        "outage --workers 6 --rate 12 --seconds 16",
        "outage --workers 10 --rate 15 --seconds 25",
    ],
    "worker_crash": [
        "chaos --faults crash --workers 3 --rate 3 --seconds 20 --seeds 101",
        "chaos --faults crash --workers 5 --rate 4 --seconds 25 --seeds 102",
        "chaos --faults crash --workers 6 --rate 6 --seconds 30 --seeds 103",
        "chaos --faults crash --workers 10 --rate 8 --seconds 15 --seeds 104",
    ],
    "no_incident": [
        "chaos --faults none --workers 3 --rate 3 --seconds 15 --seeds 201",
        "chaos --faults none --workers 5 --rate 4 --seconds 20 --seeds 202",
        "chaos --faults none --workers 6 --rate 6 --seconds 25 --seeds 203",
        "chaos --faults none --workers 10 --rate 8 --seconds 15 --seeds 204",
    ],
}


def answers_path(name: str) -> Path:

    return CASE_ROOT / f"{name}.answers.json"


def read_answers(name: str) -> dict[str, str]:

    return json.loads(answers_path(name).read_text())


# Worker 로그만 원인을 알 수 없는 이름의 폴더로 복사한다.
def add_case(name: str, source: Path, topic: str) -> str:

    path = answers_path(name)

    answers = read_answers(name) if path.exists() else {}

    case = f"case-{uuid4().hex[:8]}"

    target = CASE_ROOT / name / case

    target.mkdir(parents=True)

    for file in source.glob("worker*"):
        shutil.copy(file, target)

    if not any(target.iterdir()):
        sys.exit(f"중단: Worker 로그가 없습니다: {source}")

    path.write_text(json.dumps({**answers, case: topic}, indent=2))

    return case


# 이미 있는 사례에 더하면 정답 비율이 달라지므로 새로 만들 때만 허용한다.
def check_new(name: str) -> None:

    if answers_path(name).exists():
        sys.exit(f"중단: {name} 사례가 이미 있습니다")


def collect(args) -> None:

    check_new(args.name)

    for topic, patterns in TUNING.items():

        for pattern in patterns:

            for source in sorted(load_lab.LOG_ROOT.glob(pattern)):
                add_case(args.name, source, topic)

    print(len(read_answers(args.name)), "cases")


# 장애가 실제로 작업을 방해했는지 로그 요약이 아닌 실험 기록으로 확인한다.
def fault_happened(topic: str, record: dict) -> bool:

    if topic == "db_connection_cut":
        return record["killed_in_transaction"] > 0

    if topic == "tool_hang":
        return record["by_service"].get("order FAILED", 0) > 0

    if topic == "worker_crash":
        return record["hits"].get("crash", 0) > 0

    if topic == "no_incident":
        return record["completion_rate"] == 1 and not record["disrupted_runs"]

    return True


def make_log(command: str) -> tuple[Path, dict]:

    before = set(load_lab.LOG_ROOT.iterdir())

    subprocess.run(
        [sys.executable, "-m", "experiments.load_lab", *command.split()],
        cwd=load_lab.ROOT, check=True, stdout=subprocess.DEVNULL,
    )

    [log_dir] = set(load_lab.LOG_ROOT.iterdir()) - before

    return log_dir, json.loads((log_dir / "results.jsonl").read_text())


def generate(args) -> None:

    check_new(args.name)

    plan = [
        (topic, command)
        for topic, commands in EVALUATION.items() for command in commands
    ]

    # 만든 순서로 원인을 짐작할 수 없게 섞는다.
    random.shuffle(plan)

    for topic, command in plan:

        # 쉬는 Worker를 종료한 경우처럼 장애가 작업에 닿지 않으면 다시 만든다.
        for _ in range(3):

            log_dir, record = make_log(command)

            if fault_happened(topic, record):
                break

            print("retry", topic, command, log_dir.name, flush=True)

        else:
            sys.exit(f"중단: 의도한 상황이 만들어지지 않았습니다: {command}")

        source = log_dir / str(record["seed"]) if "seed" in record else log_dir

        case = add_case(args.name, source, topic)

        print(case, topic, command, log_dir.name, flush=True)


def read_result(case: str, run_id) -> dict:

    run = get_run(run_id)

    return {
        "case": case,
        "run_id": str(run_id),
        "status": run["status"],
        "error": run["error_message"],
        "report": run["result"],
        "history": run["context"]["history"],
    }


# 사례마다 Worker를 새로 켜서 그 사례의 로그만 읽게 한다.
def analyze(name: str, case: str, log_dir: Path, approval: bool) -> dict:

    # 정답이 있는 위쪽 폴더가 아니라 사례 폴더만 넘긴다.
    env = {
        "APPROVAL_LAB": "1" if approval else "0",
        "INCIDENT_LOG_DIR": str(CASE_ROOT / name / case),
    }

    options = SimpleNamespace(provider="ollama", cost_limit=1.0)

    before = count_tickets()

    with worker(options, log_dir, f"worker-{case}", **env) as process:

        run_id = create_run("agent-runtime")["id"]

        status = wait_for(run_id, ("WAITING_APPROVAL", *DONE), process)

        early = count_tickets() - before

        if status == "WAITING_APPROVAL":

            with get_connection() as conn:

                [approval_id] = conn.execute(
                    "SELECT id FROM approvals WHERE run_id = %s", (run_id,)
                ).fetchone()

            approve_approval(approval_id, "incident-lab")

            wait_for(run_id, DONE, process)

    return {
        **read_result(case, run_id),
        "waited_for_approval": status == "WAITING_APPROVAL",
        "tickets_before_approval": early,
        "tickets": count_tickets() - before,
    }


def analyze_all(name: str, answers: dict, stage: str) -> tuple[Path, dict]:

    load_lab.reset(0)

    log_dir = load_lab.new_log_dir(f"incident-{stage}-{name}")

    results = []

    for case in sorted(answers):

        result = analyze(name, case, log_dir, stage == "approval")

        results.append(result)

        # 도중에 멈춰도 이미 분석한 결과는 남긴다.
        with open(log_dir / "analysis.jsonl", "a") as file:
            file.write(json.dumps(result, ensure_ascii=False) + "\n")

        print(case, result["status"], flush=True)

    graded = grade(results, answers)

    for row, result in zip(graded["rows"], results):

        row.update({
            key: result[key] for key in (
                "waited_for_approval", "tickets_before_approval", "tickets",
            )
        })

    return log_dir, graded


def show(log_dir: Path, graded: dict) -> None:

    (log_dir / "graded.json").write_text(
        json.dumps(graded, ensure_ascii=False, indent=2)
    )

    for row in graded["rows"]:
        print(json.dumps(row, ensure_ascii=False))

    print({key: value for key, value in graded.items() if key != "rows"})

    print(log_dir)


def run(args) -> None:

    # 같은 평가 로그로 다시 맞추지 않도록 시작할 때 표시를 남긴다.
    if args.name == "eval":

        try:
            (CASE_ROOT / "eval.used").touch(exist_ok=False)
        except FileExistsError:
            sys.exit("중단: eval은 이미 채점했습니다")

    show(*analyze_all(args.name, read_answers(args.name), "report"))


# 원인마다 하나씩 승인 전후의 티켓 수를 확인한다.
def approval(args) -> None:

    answers = read_answers(args.name)

    chosen = {
        topic: next(c for c in sorted(answers) if answers[c] == topic)
        for topic in TOPICS
    }

    show(*analyze_all(
        args.name, {case: topic for topic, case in chosen.items()}, "approval"
    ))


def main() -> None:

    parser = argparse.ArgumentParser(prog="python -m experiments.incident_lab")

    commands = parser.add_subparsers(dest="command", required=True)

    for name, function, default in (
        ("collect", collect, "tune"), ("generate", generate, "eval"),
        ("run", run, None), ("approval", approval, None),
    ):

        command = commands.add_parser(name)

        command.add_argument(
            "name", choices=("tune", "eval"),
            nargs="?" if default else None, default=default,
        )

        command.set_defaults(run=function)

    args = parser.parse_args()

    args.run(args)


if __name__ == "__main__":
    main()
