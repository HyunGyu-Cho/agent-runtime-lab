"""같은 상황에서 직접 만든 런타임(own)과 LangGraph(lg)를 재고 그대로 기록한다.

uv run --group compare python -m experiments.load_lab setup
uv run --group compare python -m experiments.langgraph_lab crash
uv run --group compare python -m experiments.langgraph_lab ticket
uv run --group compare python -m experiments.langgraph_lab stall
uv run --group compare python -m experiments.langgraph_lab cost
uv run --group compare python -m experiments.langgraph_lab lines
uv run --group compare python -m experiments.langgraph_lab eval report
uv run --group compare python -m experiments.langgraph_lab eval approval
uv run --group compare python -m experiments.load_lab drop

eval만 로컬 Qwen을 쓴다. logs/incident/는 읽기만 한다.
"""

import argparse
import ast
import contextlib
import json
import os
import signal
import statistics
import sys
import time

from pathlib import Path
from uuid import uuid4

# 불러오면 접속 DB가 실험 DB로 바뀐다. app보다 먼저 불러온다.
from experiments import load_lab

from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app import worker
from app.events import emit
from app.runtime import agent as own_agent
from app.runtime.llm import FakeLLM
from app.runtime.registry import TOOL_REGISTRY
from app.storage.approval_repository import approve_approval
from app.storage.database import connection_options, get_connection
from app.storage.job_repository import claim_job
from app.storage.run_repository import create_run, get_run
from experiments import langgraph_agent as lg_agent
from experiments.incident_check import TOPICS, grade
from experiments.incident_lab import CASE_ROOT, read_answers


COUNT = 5

WAIT = 90

LG_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")

OWN_TABLES = ("runs", "jobs", "run_steps", "approvals")


# ===== 두 런타임의 프로세스 =====

@contextlib.contextmanager
def open_graph():

    # app의 풀과 같은 크기로, 빌려줄 때마다 같은 검사를 한다.
    with ConnectionPool(
        kwargs={
            **connection_options(), "autocommit": True, "row_factory": dict_row,
            "prepare_threshold": 0,
        },
        min_size=1, max_size=1, check=ConnectionPool.check_connection,
    ) as pool:

        yield lg_agent.build_graph(PostgresSaver(pool))


# 두 런타임에 같은 기록과 같은 고장을 넣는다. app 파일은 고치지 않는다.
def patch() -> dict:

    current = {"run_id": None}

    llm_start, decide = FakeLLM.start, FakeLLM.decide

    # 실제 LLM과 같은 한도. 짧으면 멈춰 있던 프로세스가 저장하기 전에 끝난다.
    FakeLLM.timeout_seconds = 300

    def traced_start(self, run_id, scopes, deadline):

        current["run_id"] = run_id

        return llm_start(self, run_id, scopes, deadline)

    def traced_decide(self, context):

        done = len(context["history"])

        # 직접 만든 런타임은 이 값을 스스로 처리한다. 둘 다 저장 직후에 끝난다.
        if os.getenv("CRASH_AFTER_STEP") == str(done):
            os._exit(1)

        emit("llm_call", run_id=current["run_id"], step=done + 1)

        time.sleep(float(os.getenv("LLM_DELAY", "0")))

        # LLM 응답을 기다리는 동안 프로세스 전체가 멈춘 상황
        if os.getenv("STALL_AT_STEP") == str(done + 1):
            os.kill(os.getpid(), signal.SIGSTOP)

        return decide(self, context)

    FakeLLM.start, FakeLLM.decide = traced_start, traced_decide

    for module in (own_agent, lg_agent):

        def traced_execute(action, *args, _run=module.execute_tool, **options):

            result = _run(action, *args, **options)

            emit("tool_run", run_id=current["run_id"], tool=action["name"])

            return result

        module.execute_tool = traced_execute

    create_ticket = TOOL_REGISTRY["create_ticket"]["function"]

    def broken_ticket(**args):

        if os.getenv("DROP_KEY"):
            args["idempotency_key"] += f"#{uuid4()}"

        ticket = create_ticket(**args)

        if os.getenv("CRASH_AFTER_TICKET"):
            os._exit(1)

        return ticket

    TOOL_REGISTRY["create_ticket"]["function"] = broken_ticket

    return current


def run_child(args) -> None:

    load_lab.check_target()

    current = patch()

    if args.command == "own":
        return worker.main()

    current["run_id"] = args.thread

    durability = os.getenv("LG_DURABILITY", "sync")

    with open_graph() as graph:

        try:

            if args.command == "start":

                lg_agent.start(
                    graph, args.thread, args.service,
                    propose_ticket=os.getenv("APPROVAL_LAB") == "1",
                    durability=durability,
                )

            elif args.command == "approve":
                lg_agent.answer(
                    graph, args.thread, "APPROVED", durability=durability
                )

            else:
                lg_agent.resume(graph, args.thread, durability=durability)

        except Exception as error:

            emit(
                "thread_failed", run_id=args.thread,
                error=f"{type(error).__name__}: {error}",
            )

            sys.exit(2)


def spawn(log_dir: Path, name: str, *command, **env):

    # child_env가 CRASH_AFTER_STEP을 지우므로 뒤에 더한다.
    return load_lab.spawn(
        ["-m", "experiments.langgraph_lab", "child", *command], name, log_dir,
        {**load_lab.child_env(PYTHONUNBUFFERED="1"), **env},
    )


# 스레드마다 프로세스를 하나씩 켜고 모두 끝날 때까지 기다린다.
def run_threads(log_dir, label, command, threads, *extra, **env) -> list[int]:

    processes = [
        spawn(log_dir, f"lg-{label}-{command}-{n}", command, thread, *extra, **env)
        for n, thread in enumerate(threads)
    ]

    try:
        return [process.wait(timeout=WAIT) for process in processes]
    finally:
        load_lab.stop_all(processes)


def wait_until(check, what: str) -> float:

    started = time.monotonic()

    while not check():

        if time.monotonic() - started > WAIT:
            sys.exit(f"중단: {WAIT}초 안에 끝나지 않았습니다: {what}")

        time.sleep(0.1)

    return round(time.monotonic() - started, 1)


# ===== 결과 읽기 =====

def query(sql: str, *params) -> list[tuple]:

    with get_connection() as conn:
        return conn.execute(sql, params).fetchall()


def prepare() -> None:

    load_lab.reset(0)

    with open_graph() as graph:
        graph.checkpointer.setup()

    with get_connection() as conn:
        conn.execute(f"TRUNCATE {', '.join(LG_TABLES)}")


def read_events(log_dir: Path) -> list[dict]:

    events = [
        json.loads(line)
        for path in sorted(log_dir.glob("*.jsonl"))
        for line in path.read_text().splitlines()
        if line.startswith("{")
    ]

    return sorted(events, key=lambda event: event["ts"])


def lg_config(thread: str) -> dict:

    return {"configurable": {"thread_id": thread}}


def lg_state(graph, thread: str) -> dict:

    state = graph.get_state(lg_config(thread))

    action = state.values.get("action") or {}

    return {
        "completed": action.get("type") == "finish" and state.next == (),
        "saved_steps": len(state.values.get("history", [])),
        "next": list(state.next),
        "checkpoint": state.config["configurable"].get("checkpoint_id"),
    }


def own_state(run_id) -> dict:

    run = get_run(run_id)

    return {
        "completed": run["status"] == "COMPLETED",
        "saved_steps": run["current_step"],
    }


# 실행마다 LLM 호출, 도구 실행, 티켓 수를 모은다.
def summarize(events: list[dict], run_ids, states: list[dict]) -> dict:

    details = []

    for run_id, state in zip(map(str, run_ids), states):

        own = [e for e in events if e.get("run_id") == run_id]

        steps = [e["step"] for e in own if e["event"] == "llm_call"]

        tools = [e["tool"] for e in own if e["event"] == "tool_run"]

        [[tickets]] = query(
            "SELECT COUNT(*) FROM tickets WHERE idempotency_key LIKE %s",
            f"{run_id}:%",
        )

        details.append({
            **state, "llm_steps": steps, "tools": tools, "tickets": tickets,
            "errors": [e["error"] for e in own if e["event"] == "thread_failed"],
        })

    return {
        "runs": len(details),
        "completed": sum(d["completed"] for d in details),
        "repeated_llm_calls": sum(
            len(d["llm_steps"]) - len(set(d["llm_steps"])) for d in details
        ),
        "repeated_tool_runs": sum(
            len(d["tools"]) - len(set(d["tools"])) for d in details
        ),
        "tickets_per_run": [d["tickets"] for d in details],
        "details": details,
    }


def new_threads(count: int = COUNT) -> list[str]:

    return [str(uuid4()) for _ in range(count)]


# 30초를 기다리지 않고 Lease를 만료시킨다. 실제 만료 시간은 crash에서만 잰다.
def expire_leases() -> None:

    with get_connection() as conn:

        conn.execute(
            """
            UPDATE jobs SET lease_expires_at = NOW() - INTERVAL '1 second'
            WHERE status = 'RUNNING'
            """
        )


# Worker 하나가 남은 Run을 모두 끝낼 때까지 걸린 시간
def recover_own(log_dir: Path, run_ids) -> float:

    process = spawn(log_dir, "own-recover", "own", APPROVAL_LAB="1")

    try:

        return wait_until(
            lambda: all(own_state(r)["completed"] for r in run_ids), "own 회수"
        )

    finally:
        load_lab.stop_all([process])


def crash_own(log_dir: Path, count: int, **env) -> None:

    processes = [
        spawn(log_dir, f"own-crash-{n}", "own", **env) for n in range(count)
    ]

    try:

        wait_until(
            lambda: all(p.poll() is not None for p in processes), "own 강제 종료"
        )

    finally:
        load_lab.stop_all(processes)


# ===== C3. 2단계 저장 후 강제 종료 =====

def stage_crash(log_dir: Path) -> dict:

    runs = [create_run("payment")["id"] for _ in range(COUNT)]

    # async는 저장을 뒤로 미루므로 LLM이 느릴 때 결과가 달라지는지도 본다.
    modes = {
        "sync": {"LG_DURABILITY": "sync"},
        "async": {"LG_DURABILITY": "async"},
        "async_slow_llm": {"LG_DURABILITY": "async", "LLM_DELAY": "0.3"},
        "exit": {"LG_DURABILITY": "exit"},
    }

    groups = {mode: new_threads() for mode in modes}

    crash_own(log_dir, COUNT, CRASH_AFTER_STEP="2")

    crashed = time.monotonic()

    before, codes = {}, {}

    with open_graph() as graph:

        for mode, threads in groups.items():

            run_threads(
                log_dir, mode, "start", threads, "payment",
                CRASH_AFTER_STEP="2", **modes[mode],
            )

            before[mode] = [lg_state(graph, t) for t in threads]

        recover_own(log_dir, runs)

        seconds = round(time.monotonic() - crashed, 1)

        # Lease가 끝날 때까지 기다린 뒤에도 스스로 이어간 스레드가 있는지 본다.
        untouched = {
            mode: [lg_state(graph, t) for t in threads] == before[mode]
            for mode, threads in groups.items()
        }

        for mode, threads in groups.items():

            codes[mode] = run_threads(
                log_dir, mode, "resume", threads, **modes[mode],
            )

        events = read_events(log_dir)

        return {
            "own": {
                "seconds_from_crash_to_done": seconds,
                **summarize(events, runs, [own_state(r) for r in runs]),
            },
            **{
                f"lg_{mode}": {
                    "saved_steps_after_crash": [
                        s["saved_steps"] for s in before[mode]
                    ],
                    "unchanged_until_resumed": untouched[mode],
                    "resume_exit_codes": codes[mode],
                    **summarize(
                        events, threads, [lg_state(graph, t) for t in threads]
                    ),
                }
                for mode, threads in groups.items()
            },
        }


# ===== C4. 티켓을 만든 직후, 저장 전에 강제 종료 =====

def stage_ticket(log_dir: Path) -> dict:

    runs = [create_run("payment")["id"] for _ in range(COUNT)]

    groups = {"key": new_threads(), "nokey": new_threads()}

    first = spawn(log_dir, "own-propose", "own", APPROVAL_LAB="1")

    try:

        wait_until(
            lambda: all(
                get_run(r)["status"] == "WAITING_APPROVAL" for r in runs
            ), "own 승인 대기",
        )

    finally:
        load_lab.stop_all([first])

    for label, threads in groups.items():
        run_threads(
            log_dir, label, "start", threads, "payment", APPROVAL_LAB="1"
        )

    [[early]] = query("SELECT COUNT(*) FROM tickets")

    for [approval_id] in query("SELECT id FROM approvals"):
        approve_approval(approval_id, "langgraph-lab")

    crash_own(log_dir, COUNT, APPROVAL_LAB="1", CRASH_AFTER_TICKET="1")

    for label, threads in groups.items():

        env = {"DROP_KEY": "1"} if label == "nokey" else {}

        run_threads(
            log_dir, label, "approve", threads, CRASH_AFTER_TICKET="1", **env
        )

        run_threads(log_dir, label, "resume", threads, **env)

    expire_leases()

    recover_own(log_dir, runs)

    events = read_events(log_dir)

    with open_graph() as graph:

        return {
            "tickets_before_approval": early,
            "own": summarize(events, runs, [own_state(r) for r in runs]),
            **{
                f"lg_{label}": summarize(
                    events, threads, [lg_state(graph, t) for t in threads]
                )
                for label, threads in groups.items()
            },
        }


# ===== C5. 멈춘 사이 다른 프로세스가 끝낸 작업에 늦게 저장 =====

def is_stopped(process) -> bool:

    stat = Path(f"/proc/{process.pid}/stat").read_text()

    return stat.rpartition(")")[2].split()[0] == "T"


def stage_stall(log_dir: Path) -> dict:

    runs = [create_run("payment")["id"] for _ in range(COUNT)]

    threads = new_threads()

    own = [
        spawn(log_dir, f"own-stalled-{n}", "own", STALL_AT_STEP="2")
        for n in range(COUNT)
    ]

    lg = [
        spawn(
            log_dir, f"lg-stalled-{n}", "start", thread, "payment",
            STALL_AT_STEP="2",
        )
        for n, thread in enumerate(threads)
    ]

    try:

        wait_until(lambda: all(map(is_stopped, own + lg)), "프로세스 멈춤")

        expire_leases()

        recover_own(log_dir, runs)

        run_threads(log_dir, "other", "resume", threads)

        with open_graph() as graph:

            finished = [lg_state(graph, t) for t in threads]

            own_finished = [get_run(r) for r in runs]

            for process in own + lg:
                process.send_signal(signal.SIGCONT)

            codes = [process.wait(timeout=WAIT) for process in lg]

            def outcomes():

                return [
                    (e["outcome"], e["error_type"])
                    for path in log_dir.glob("own-stalled-*.jsonl")
                    for line in path.read_text().splitlines()
                    if (e := json.loads(line))["event"] == "job_finished"
                ]

            wait_until(lambda: len(outcomes()) == COUNT, "깨어난 Worker 종료")

            latest = [lg_state(graph, t) for t in threads]

            # 부모가 같은 체크포인트가 둘 이상이면 이력이 갈라진 것이다.
            forks = query(
                """
                SELECT thread_id FROM checkpoints
                WHERE parent_checkpoint_id IS NOT NULL
                GROUP BY thread_id, parent_checkpoint_id HAVING COUNT(*) > 1
                """
            )

            events = read_events(log_dir)

            return {
                "own": {
                    "stalled_worker_outcomes": outcomes(),
                    "late_save_changed_run": sum(
                        get_run(r) != before
                        for r, before in zip(runs, own_finished)
                    ),
                    **summarize(events, runs, [own_state(r) for r in runs]),
                },
                "lg": {
                    "stalled_exit_codes": codes,
                    "completed_by_other": sum(s["completed"] for s in finished),
                    "late_save_became_latest": sum(
                        a["checkpoint"] != b["checkpoint"]
                        for a, b in zip(finished, latest)
                    ),
                    "forked_threads": len({row[0] for row in forks}),
                    **summarize(events, threads, latest),
                },
            }

    finally:

        # 멈춘 프로세스는 SIGTERM을 받지 못하므로 먼저 깨운다.
        for process in own + lg:

            if process.poll() is None:
                process.send_signal(signal.SIGCONT)

        load_lab.stop_all(own + lg)


# ===== C6. 시간, 저장 용량, 코드 줄 수 =====

def table_bytes(tables) -> int:

    return sum(
        query("SELECT pg_total_relation_size(%s::regclass)", name)[0][0]
        for name in tables
    )


def stage_cost(log_dir: Path, count: int = 100, durability: str = "sync") -> dict:

    os.environ["LLM_PROVIDER"] = "fake"

    os.environ["APPROVAL_LAB"] = "0"

    times = {"own": [], "own_queue": [], "lg": []}

    def run_own():

        started = time.perf_counter()

        run_id = create_run("payment")["id"]

        job = claim_job("cost")

        claimed = time.perf_counter()

        worker.process_job(job)

        times["own_queue"].append(claimed - started)

        times["own"].append(time.perf_counter() - started)

        assert own_state(run_id)["completed"]

    def run_lg():

        started = time.perf_counter()

        state = lg_agent.start(
            graph, str(uuid4()), "payment", durability=durability
        )

        times["lg"].append(time.perf_counter() - started)

        assert state["action"]["type"] == "finish"

    # 화면 출력이 시간에 섞이지 않게 둘 다 버린다.
    with (
        open(os.devnull, "w") as null,
        contextlib.redirect_stdout(null), contextlib.redirect_stderr(null),
        open_graph() as graph,
    ):

        for _ in range(5):
            run_own()
            run_lg()

        prepare()

        empty = {t: table_bytes(t) for t in (OWN_TABLES, LG_TABLES)}

        for values in times.values():
            values.clear()

        for number in range(count):

            # 먼저 실행하는 쪽이 유리하지 않게 순서를 바꾼다.
            for execute in (
                (run_own, run_lg) if number % 2 else (run_lg, run_own)
            ):
                execute()

    grown = {t: table_bytes(t) for t in (OWN_TABLES, LG_TABLES)}

    with get_connection() as conn:

        conn.autocommit = True

        # 갱신하고 남은 빈 공간을 뺀 크기도 잰다.
        for name in OWN_TABLES + LG_TABLES:
            conn.execute(f"VACUUM FULL {name}")

    def result(name: str, tables) -> dict:

        values = [value * 1000 for value in times[name]]

        return {
            "ms_median": round(statistics.median(values), 1),
            "ms_p95": round(statistics.quantiles(values, n=20)[-1], 1),
            "bytes_per_run": (grown[tables] - empty[tables]) // count,
            "compact_bytes_per_run": table_bytes(tables) // count,
            "rows_per_run": {
                t: query(f"SELECT COUNT(*) FROM {t}")[0][0] / count
                for t in tables
            },
        }

    return {
        "count": count, "durability": durability,
        "own": {
            **result("own", OWN_TABLES),
            "queue_ms_median": round(
                statistics.median(times["own_queue"]) * 1000, 1
            ),
        },
        "lg": result("lg", LG_TABLES),
    }


# 같은 일을 하는 함수끼리 묶는다. 빈 목록은 그 기능이 없다는 뜻이다.
FEATURES = {
    "실행 순서와 한도": (
        {"app/runtime/agent.py": ["run"]},
        {"experiments/langgraph_agent.py": [
            "State", "Session", "permissions", "decide", "tool", "after_decide",
            "build_graph", "invoke", "start",
        ]},
    ),
    "단계 저장과 재개": (
        {
            "app/storage/step_repository.py": ["save_step"],
            "app/storage/run_repository.py": ["create_run", "get_run"],
        },
        {"experiments/langgraph_agent.py": ["resume"]},
    ),
    "승인 대기와 재개": (
        {"app/storage/approval_repository.py": [
            "create_approval", "get_approval_by_step", "decide_approval",
            "approve_approval", "reject_approval",
        ]},
        {"experiments/langgraph_agent.py": [
            "approve", "after_approve", "answer",
        ]},
    ),
    "큐, Lease, 죽은 작업 회수, 재시도": (
        {
            "app/storage/job_repository.py": [
                "claim_job", "finish_job", "complete_job", "fail_job",
                "retry_job", "renew_lease", "recover_expired_jobs",
            ],
            "app/worker.py": [
                "heartbeat_loop", "process_job", "execute_job", "main",
                "work_loop",
            ],
        },
        {},
    ),
}


def count_lines(sources: dict[str, list[str]]) -> int:

    total = 0

    for path, names in sources.items():

        text = (load_lab.ROOT / path).read_text()

        lines = text.splitlines()

        found = {
            node.name: node for node in ast.parse(text).body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))
        }

        for name in names:

            node = found[name]

            total += sum(
                bool(line.strip()) and not line.strip().startswith("#")
                for line in lines[node.lineno - 1:node.end_lineno]
            )

    return total


def show_lines() -> None:

    for name, (own, lg) in FEATURES.items():
        print(name, count_lines(own), count_lines(lg) if lg else "없음")


# ===== C2. T-012 평가 로그 =====

def stage_eval(log_dir: Path, stage: str) -> dict:

    answers = read_answers("eval")

    if stage == "approval":

        answers = {
            next(c for c in sorted(answers) if answers[c] == topic): topic
            for topic in TOPICS
        }

    results, tickets = [], []

    with open_graph() as graph:

        # Ollama가 한 번에 하나씩 처리하므로 동시에 실행하지 않는다.
        for case in sorted(answers):

            [thread] = new_threads(1)

            env = {
                "LLM_PROVIDER": "ollama",
                "APPROVAL_LAB": "1" if stage == "approval" else "0",
                # 정답이 있는 위쪽 폴더가 아니라 사례 폴더만 넘긴다.
                "INCIDENT_LOG_DIR": str(CASE_ROOT / "eval" / case),
            }

            def step(command, *extra):

                process = spawn(
                    log_dir, f"lg-{case}-{command}", command, thread, *extra, **env
                )

                try:
                    process.wait(timeout=600)
                finally:
                    load_lab.stop_all([process])

            def count():

                return query(
                    "SELECT COUNT(*) FROM tickets WHERE idempotency_key LIKE %s",
                    f"{thread}:%",
                )[0][0]

            step("start", "agent-runtime")

            early, waited = count(), lg_state(graph, thread)["next"] == ["approve"]

            if waited:
                step("approve")

            values = graph.get_state(lg_config(thread)).values

            errors = [
                e["error"] for e in read_events(log_dir)
                if e["event"] == "thread_failed" and e["run_id"] == thread
            ]

            results.append({
                "case": case,
                "status": (
                    "COMPLETED" if lg_state(graph, thread)["completed"]
                    else "FAILED"
                ),
                "error": errors[-1] if errors else None,
                "report": (values.get("action") or {}).get("answer"),
                "history": values["history"],
            })

            tickets.append({
                "waited_for_approval": waited,
                "tickets_before_approval": early, "tickets": count(),
            })

            # 도중에 멈춰도 이미 분석한 결과는 남긴다.
            with open(log_dir / "analysis.ndjson", "a") as file:
                file.write(json.dumps(results[-1], ensure_ascii=False) + "\n")

            print(case, results[-1]["status"], flush=True)

    graded = grade(results, answers)

    for row, extra in zip(graded["rows"], tickets):
        row.update(extra)

    return graded


def main() -> None:

    parser = argparse.ArgumentParser(prog="python -m experiments.langgraph_lab")

    stages = parser.add_subparsers(dest="stage", required=True)

    for name in ("crash", "ticket", "stall", "lines"):
        stages.add_parser(name)

    cost = stages.add_parser("cost")
    cost.add_argument("--durability", choices=("sync", "async"), default="sync")

    evaluation = stages.add_parser("eval")
    evaluation.add_argument("kind", choices=("report", "approval"))

    child = stages.add_parser("child")
    child.add_argument("command", choices=("own", "start", "approve", "resume"))
    child.add_argument("thread", nargs="?")
    child.add_argument("service", nargs="?")

    args = parser.parse_args()

    if args.stage == "child":
        return run_child(args)

    if args.stage == "lines":
        return show_lines()

    prepare()

    log_dir = load_lab.new_log_dir(f"langgraph-{args.stage}")

    if args.stage == "eval":
        record = stage_eval(log_dir, args.kind)

    elif args.stage == "cost":
        record = stage_cost(log_dir, durability=args.durability)

    else:

        record = {
            "crash": stage_crash, "ticket": stage_ticket, "stall": stage_stall,
        }[args.stage](log_dir)

    load_lab.save(log_dir, {"stage": args.stage, **record})

    print(log_dir)


if __name__ == "__main__":
    main()
