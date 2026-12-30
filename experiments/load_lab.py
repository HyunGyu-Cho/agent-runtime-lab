"""전용 DB에서 요청과 Worker 수를 늘려 먼저 막히는 자원을 찾는다.

uv run python -m experiments.load_lab setup
uv run python -m experiments.load_lab workers
uv run python -m experiments.load_lab api
uv run python -m experiments.load_lab combined --workers 8 --limit 50
uv run python -m experiments.load_lab compare --workers 8
uv run python -m experiments.load_lab outage --workers 8
uv run python -m experiments.load_lab kill --workers 8
uv run python -m experiments.load_lab hang --workers 4
uv run python -m experiments.load_lab chaos --workers 8 --seeds 1 2 3
uv run python -m experiments.load_lab idle --workers 64
uv run python -m experiments.load_lab drop
"""

import argparse
import http.client
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

LOAD_DB = "agent_runtime_load"

# drop이 다른 용도의 DB를 지우지 않도록 남기는 표시
DB_COMMENT = "created by experiments/load_lab.py"

# app을 불러오기 전에 접속 DB를 바꾼다. .env는 이미 있는 값을 덮어쓰지 않는다.
os.environ["POSTGRES_DB"] = LOAD_DB

import psycopg  # noqa: E402

from app import auth, metrics  # noqa: E402
from app.storage.database import connection_options, get_connection  # noqa: E402
from experiments import recovery_check  # noqa: E402


LOG_ROOT = ROOT / "logs" / "load"

API_PORT = 8123

# 역할별 실험용 키. API를 켤 때 새로 만들고 원문은 메모리에만 둔다.
API_KEYS: dict[str, str] = {}

WARMUP = 1.0

MIN_FREE_MEMORY_GB = 2

# chaos에서 도구마다 걸리는 시간
CHAOS_TOOL_DELAY = 0.2

CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


# ===== 실험 DB =====

def child_env(**extra) -> dict:

    env = {
        **os.environ,
        "APPROVAL_LAB": "0",
        "WORKER_DELAY": "0",
        # 부하 실험이 실제 LLM을 호출하지 않게 한다.
        "LLM_PROVIDER": "fake",
        **extra,
    }

    env.pop("CRASH_AFTER_STEP", None)

    return env


# 실제 접속한 DB가 실험 DB가 아니면 중단
def check_target() -> None:

    with get_connection() as conn:

        [name] = conn.execute("SELECT current_database()").fetchone()

    if name != LOAD_DB:

        sys.exit(f"중단: 접속한 DB가 {LOAD_DB}가 아니라 {name}입니다")


def admin_connection():

    return psycopg.connect(
        host="127.0.0.1",
        port=os.getenv("POSTGRES_PORT"),
        dbname="postgres",
        user=os.getenv("POSTGRES_USER"),
        password=os.getenv("POSTGRES_PASSWORD"),
        connect_timeout=5,
        autocommit=True,
    )


def database_comment(admin) -> tuple | None:

    return admin.execute(
        """
        SELECT shobj_description(oid, 'pg_database')
        FROM pg_database
        WHERE datname = %s
        """,
        (LOAD_DB,),
    ).fetchone()


def setup() -> None:

    with admin_connection() as admin:

        if database_comment(admin) is not None:

            sys.exit(f"{LOAD_DB}가 이미 있습니다. drop을 먼저 실행하세요")

        admin.execute(f"CREATE DATABASE {LOAD_DB}")

        admin.execute(f"COMMENT ON DATABASE {LOAD_DB} IS '{DB_COMMENT}'")

    check_target()

    for path in sorted((ROOT / "sql").glob("*.sql")):

        with get_connection() as conn:

            conn.execute(path.read_text(encoding="utf-8"))

    print(f"{LOAD_DB} 생성 완료")


def drop() -> None:

    with admin_connection() as admin:

        found = database_comment(admin)

        if found is None:

            print(f"{LOAD_DB}가 없습니다")

            return

        if found[0] != DB_COMMENT:

            sys.exit(f"중단: {LOAD_DB}는 이 스크립트가 만든 DB가 아닙니다")

        admin.execute(f"DROP DATABASE {LOAD_DB} WITH (FORCE)")

    print(f"{LOAD_DB} 삭제 완료")


# 이전 측정의 데이터를 비우고 대기 Job을 미리 채운다.
def reset(jobs: int) -> None:

    check_target()

    context = json.dumps({
        "service": "payment", "logs": None, "manual": None, "history": [],
    })

    with get_connection() as conn:

        conn.autocommit = True

        conn.execute("TRUNCATE runs, jobs, run_steps, approvals, tickets")

        conn.execute(
            """
            WITH created AS (
                INSERT INTO runs (service, context)
                SELECT 'payment', %s::jsonb FROM generate_series(1, %s)
                RETURNING id
            )
            INSERT INTO jobs (run_id) SELECT id FROM created
            """,
            (context, jobs),
        )

        conn.execute("ANALYZE runs, jobs")

        conn.execute("CHECKPOINT")


# ===== 프로세스 =====

def spawn(command: list[str], name: str, log_dir: Path, env: dict):

    with (
        open(log_dir / f"{name}.out", "w") as out,
        open(log_dir / f"{name}.jsonl", "w") as err,
    ):

        return subprocess.Popen(
            [sys.executable, *command],
            cwd=ROOT, stdout=out, stderr=err,
            # 프로세스별 연결 수를 셀 수 있게 이름을 붙인다.
            env={**env, "PGAPPNAME": name},
        )


def stop_all(processes) -> None:

    for process in processes:
        process.terminate()

    for process in processes:

        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def spawn_worker(name: str, log_dir: Path, variant: str, **extra):

    command = ["-m", "app.worker"]

    if variant in ("direct", "no-check", "hang", "chaos"):
        command = ["-m", "experiments.load_lab", "patched-worker", variant]

    elif variant == "pool-2":
        extra["WORKER_DB_POOL_SIZE"] = "2"

    elif variant == "sync-off":
        extra["PGOPTIONS"] = "-c synchronous_commit=off"

    return spawn(command, name, log_dir, child_env(**extra))


@contextmanager
def running_workers(
    count: int, log_dir: Path, variant: str = "base", **extra
):

    check_target()

    processes = [
        spawn_worker(f"worker-{n}", log_dir, variant, **extra)
        for n in range(count)
    ]

    try:
        yield processes
    finally:
        stop_all(processes)


# 모든 Worker가 첫 Job을 가져갈 때까지 기다린다.
def wait_for_first_claims(count: int, log_dir: Path) -> None:

    deadline = time.monotonic() + 30

    while time.monotonic() < deadline:

        if all(
            (log_dir / f"worker-{n}.jsonl").stat().st_size
            for n in range(count)
        ):
            return

        time.sleep(0.05)

    sys.exit("중단: 30초 안에 시작하지 못한 Worker가 있습니다")


def api_headers(role: str) -> dict:

    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {API_KEYS[role]}",
    }


# 사용자의 키 파일 대신 임시 폴더의 키 파일을 쓴다.
@contextmanager
def temporary_keys():

    with tempfile.TemporaryDirectory() as folder:

        path = Path(folder) / "api-keys"

        for role in auth.ROLES:
            API_KEYS[role] = auth.create_key(f"load-{role}", role, path)

        yield path


@contextmanager
def running_api(log_dir: Path):

    with temporary_keys() as path, api_process(log_dir, path) as process:

        yield process


@contextmanager
def api_process(log_dir: Path, keys_path: Path):

    check_target()

    # 다른 프로그램이 쓰는 포트로 요청을 보내지 않는다.
    with socket.socket() as probe:

        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        probe.bind(("127.0.0.1", API_PORT))

    process = spawn(
        ["-m", "uvicorn", "app.api:app", "--host", "127.0.0.1",
         "--port", str(API_PORT), "--log-level", "warning",
         # 느린 요청 속도에서 유휴 연결이 끊겨 생기는 오류를 막는다.
         "--timeout-keep-alive", "75"],
        "api", log_dir, child_env(API_KEYS_FILE=str(keys_path)),
    )

    try:

        for _ in range(100):

            try:
                with socket.create_connection(("127.0.0.1", API_PORT), 1):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            sys.exit("중단: API가 시작되지 않았습니다")

        yield process

    finally:
        stop_all([process])


# 풀 대신 매번 새로 연결한다. (풀 적용 전 방식)
class DirectPool:

    def connection(self):

        return get_connection()

    def close(self) -> None:
        pass


# order 요청에서만 멈추는 로그 조회
def search_logs_hang(service: str) -> list[str]:

    if service == "order":
        time.sleep(600)

    return ["ERROR: Database connection timeout"]


# 실제 도구처럼 시간이 걸리고 가끔 멈추는 로그 조회
def search_logs_chaos(service: str) -> list[str]:

    from app.runtime.tools import search_logs

    time.sleep(CHAOS_TOOL_DELAY)

    if random.random() < float(os.environ["CHAOS_HANG_RATE"]):
        time.sleep(600)

    return search_logs(service)


def get_runbook_chaos(topic: str) -> str:

    from app.runtime.tools import get_runbook

    time.sleep(CHAOS_TOOL_DELAY)

    return get_runbook(topic)


# 티켓은 저장됐지만 단계는 저장되지 않은 순간을 늘린다.
def create_ticket_chaos(**args) -> dict:

    from app.runtime.tools import create_ticket

    ticket = create_ticket(**args)

    time.sleep(CHAOS_TOOL_DELAY)

    return ticket


# 앱 코드를 바꾸지 않고 연결 방식이나 도구만 바꾼 비교용 Worker
def patched_worker(variant: str) -> None:

    # chaos는 DB 접속이 막힌 동안에도 Worker를 켜므로 설정만 확인한다.
    if variant != "chaos":
        check_target()

    elif connection_options()["dbname"] != LOAD_DB:
        sys.exit("중단: 실험 DB가 아닙니다")

    from app import worker
    from app.storage import database

    if variant == "direct":

        database.create_pool = lambda size: DirectPool()

    elif variant == "hang":

        from app.runtime.registry import TOOL_REGISTRY

        TOOL_REGISTRY["search_logs"]["function"] = search_logs_hang

        TOOL_REGISTRY["search_logs"]["timeout_seconds"] = 0.5

    elif variant == "chaos":

        from app.runtime.registry import TOOL_REGISTRY

        TOOL_REGISTRY["search_logs"]["function"] = search_logs_chaos

        TOOL_REGISTRY["search_logs"]["timeout_seconds"] = 1

        TOOL_REGISTRY["get_runbook"]["function"] = get_runbook_chaos

        TOOL_REGISTRY["create_ticket"]["function"] = create_ticket_chaos

    else:

        create_pool = database.create_pool

        # 빌려줄 때마다 하는 연결 검사만 끈다.
        def without_check(size):

            pool = create_pool(size)

            pool._check = None

            return pool

        database.create_pool = without_check

    worker.main()


# ===== 자원 측정 =====

def host_cpu_seconds() -> float:

    fields = Path("/proc/stat").read_text().splitlines()[0].split()[1:9]

    user, nice, system, _, _, irq, softirq, steal = map(int, fields)

    return (user + nice + system + irq + softirq + steal) / CLOCK_TICKS


def process_cpu_seconds(processes) -> float:

    total = 0

    for process in processes:

        fields = Path(f"/proc/{process.pid}/stat").read_text()

        fields = fields.rsplit(")", 1)[1].split()

        total += int(fields[11]) + int(fields[12])

    return total / CLOCK_TICKS


# PostgreSQL 컨테이너 전체의 누적 CPU 시간
def postgres_cpu_seconds(conn) -> float:

    [text] = conn.execute(
        "SELECT pg_read_file('/sys/fs/cgroup/cpu.stat')"
    ).fetchone()

    return int(text.split()[1]) / 1e6


def time_wait_sockets() -> int:

    for line in Path("/proc/net/sockstat").read_text().splitlines():

        if line.startswith("TCP:"):

            fields = line.split()

            return int(fields[fields.index("tw") + 1])

    return 0


def free_memory_gb() -> float:

    for line in Path("/proc/meminfo").read_text().splitlines():

        if line.startswith("MemAvailable"):

            return int(line.split()[1]) / 1024 / 1024

    return 0.0


def completed_jobs(conn) -> int:

    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status = 'COMPLETED'"
    ).fetchone()[0]


# PostgreSQL이 연결 한도 때문에 거부한 횟수
def rejected_connections(since: str) -> int:

    result = subprocess.run(
        ["docker", "compose", "logs", "--no-log-prefix",
         "--since", since, "postgres"],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )

    output = result.stdout + result.stderr

    return (
        output.count("too many clients")
        + output.count("remaining connection slots")
    )


# 측정 구간 동안 0.1초마다 DB 상태를, 0.25초마다 연결 시간을 잰다.
class Monitor:

    def __init__(self, processes: dict[str, list]):

        self.processes = processes

        self.stop_event = threading.Event()

        self.waits = Counter()

        self.connections = []

        # worker, api처럼 종류별로 프로세스 하나가 쓴 최대 연결 수
        self.per_process = Counter()

        self.queue = []

        self.time_wait = []

        self.connect_seconds = []

        self.connect_errors = 0

        self.min_memory = free_memory_gb()

    def snapshot(self) -> dict:

        return {
            "at": time.perf_counter(),
            "completed": completed_jobs(self.conn),
            "postgres": postgres_cpu_seconds(self.conn),
            "host": host_cpu_seconds(),
            "driver": time.process_time(),
            **{
                name: process_cpu_seconds(group)
                for name, group in self.processes.items()
            },
        }

    def watch_database(self) -> None:

        with get_connection() as conn:

            conn.autocommit = True

            while not self.stop_event.wait(0.1):

                rows = conn.execute(
                    """
                    SELECT datname = current_database() AND state = 'active',
                           COALESCE(wait_event_type || ':' || wait_event,
                                    'CPU'),
                           COUNT(*),
                           application_name
                    FROM pg_stat_activity
                    WHERE backend_type = 'client backend'
                      AND pid NOT IN (pg_backend_pid(), %s)
                    GROUP BY 1, 2, 4
                    """,
                    (self.conn.info.backend_pid,),
                ).fetchall()

                self.connections.append(sum(row[2] for row in rows))

                held = Counter()

                for active, wait, count, name in rows:

                    held[name] += count

                    if active:
                        self.waits[wait] += count

                for name, count in held.items():

                    kind = name.split("-")[0]

                    self.per_process[kind] = max(
                        self.per_process[kind], count
                    )

                self.queue.append(metrics.count_queued_jobs(conn))

                self.time_wait.append(time_wait_sockets())

                self.min_memory = min(self.min_memory, free_memory_gb())

    def watch_connect(self) -> None:

        while not self.stop_event.wait(0.25):

            started = time.perf_counter()

            try:
                get_connection().close()
            except psycopg.OperationalError:
                self.connect_errors += 1
            else:
                self.connect_seconds.append(time.perf_counter() - started)

    def __enter__(self):

        # 부하 중에 연결이 거부돼도 측정은 계속하도록 미리 연결한다.
        self.conn = get_connection()

        self.conn.autocommit = True

        self.since = datetime.now(timezone.utc).isoformat()

        self.threads = [
            threading.Thread(target=self.watch_database, daemon=True),
            threading.Thread(target=self.watch_connect, daemon=True),
        ]

        self.before = self.snapshot()

        for thread in self.threads:
            thread.start()

        return self

    def __exit__(self, *args):

        self.after = self.snapshot()

        self.stop_event.set()

        for thread in self.threads:
            thread.join()

        self.conn.close()

    def result(self) -> dict:

        elapsed = self.after["at"] - self.before["at"]

        def per_second(name):

            return (self.after[name] - self.before[name]) / elapsed

        total_waits = sum(self.waits.values()) or 1

        connect = metrics.describe(self.connect_seconds)

        return {
            "seconds": round(elapsed, 2),
            "jobs_per_second": round(per_second("completed"), 1),
            # CPU는 사용한 코어 수로 표시한다.
            "cpu": {
                name: round(per_second(name), 2)
                for name in ("host", "postgres", "driver", *self.processes)
            },
            "cores": os.cpu_count(),
            "connections_peak": max(self.connections, default=0),
            "connections_per_process": {
                name: self.per_process[name] for name in self.per_process
                if name in ("worker", "api")
            },
            "rejected": rejected_connections(self.since),
            "probe_errors": self.connect_errors,
            "connect_ms": connect and {
                key: round(connect[key] * 1000, 1) for key in ("p50", "p95")
            },
            "active_waits": {
                name: round(count / total_waits, 2)
                for name, count in self.waits.most_common(4)
            },
            "active_backends": round(
                total_waits / max(len(self.connections), 1), 1
            ),
            "time_wait_peak": max(self.time_wait, default=0),
            "queue_first": self.queue[0] if self.queue else None,
            "queue_last": self.queue[-1] if self.queue else None,
            "free_memory_gb": round(self.min_memory, 1),
        }


# ===== 결과 기록 =====

def new_log_dir(stage: str) -> Path:

    path = LOG_ROOT / f"{datetime.now():%Y%m%d-%H%M%S}-{stage}"

    path.mkdir(parents=True)

    return path


def save(log_dir: Path, record: dict) -> None:

    with open(log_dir / "results.jsonl", "a") as file:

        file.write(json.dumps(record, ensure_ascii=False) + "\n")

    print(json.dumps(record, ensure_ascii=False), flush=True)


# 오류나 메모리 부족이면 부하를 더 늘리지 않는다.
def must_stop(record: dict) -> bool:

    reasons = []

    if record["rejected"] or record["probe_errors"]:
        reasons.append("DB 연결 거부")

    if record.get("errors"):
        reasons.append("요청 오류")

    if record["free_memory_gb"] < MIN_FREE_MEMORY_GB:
        reasons.append("메모리 부족")

    if reasons:
        print(f"부하 증가 중단: {', '.join(reasons)}")

    return bool(reasons)


def read_worker_events(log_dir: Path) -> list[dict]:

    lines = []

    for path in log_dir.glob("worker-*.jsonl"):
        lines.extend(path.read_text().splitlines())

    return metrics.parse_lines(lines)[0]


# ===== A와 D. Worker =====

def measure_workers(
    count: int, log_dir: Path, seconds: float, jobs: int, variant: str
) -> dict:

    log_dir.mkdir()

    reset(jobs)

    with running_workers(count, log_dir, variant) as workers:

        wait_for_first_claims(count, log_dir)

        time.sleep(WARMUP)

        with Monitor({"workers": workers}) as monitor:
            time.sleep(seconds)

    with get_connection() as conn:

        in_db = completed_jobs(conn)

        [[failed, expired]] = conn.execute(
            """
            SELECT COUNT(*) FILTER (WHERE status = 'FAILED'),
                   COUNT(*) FILTER (WHERE failure_count > 0)
            FROM jobs
            """
        ).fetchall()

    summary = metrics.summarize(read_worker_events(log_dir))

    record = {
        "variant": variant,
        "workers": count,
        **monitor.result(),
        "processing_ms": {
            key: round(summary["processing"][key] * 1000, 1)
            for key in ("p50", "p95")
        },
        # 커밋과 기록 사이에 종료된 Worker 때문에 Worker 수만큼 다를 수 있다.
        "completed_in_db": in_db,
        "completed_in_log": summary["completed_runs"],
        "errors": failed + expired,
    }

    if not record["queue_last"]:
        sys.exit("중단: 측정 중 대기 Job이 떨어졌습니다. --jobs를 늘리세요")

    return record


def stage_workers(args) -> None:

    log_dir = new_log_dir("workers")

    for count in args.counts:

        record = measure_workers(
            count, log_dir / str(count), args.seconds, args.jobs, "base"
        )

        save(log_dir, {"stage": "A", **record})

        if must_stop(record):
            break


# Worker 수를 고정하고 한 조건만 바꾼다.
def stage_compare(args) -> None:

    log_dir = new_log_dir("compare")

    for variant in args.variants:

        record = measure_workers(
            args.workers, log_dir / variant, args.seconds, args.jobs, variant
        )

        save(log_dir, {"stage": "D", **record})


# ===== B와 C. 요청 =====

class Client:

    def __init__(self):

        self.results = []

        # 접수 응답을 받은 Run
        self.run_ids = []

        self.local = threading.local()

    # 요청 시각을 넘기면 밀려서 늦게 보낸 시간도 응답 시간에 포함한다.
    def post(
        self, scheduled: float | None = None, service: str = "payment"
    ) -> None:

        started = scheduled or time.perf_counter()

        try:

            conn = getattr(self.local, "conn", None)

            if conn is None:

                conn = self.local.conn = http.client.HTTPConnection(
                    "127.0.0.1", API_PORT, timeout=30
                )

            conn.request(
                "POST", "/runs", json.dumps({"service": service}),
                api_headers("requester"),
            )

            response = conn.getresponse()

            body = response.read()

            status = response.status

            if status == 202:
                self.run_ids.append(json.loads(body)["run_id"])

            # 처리하지 못한 예외(500)가 나면 uvicorn이 연결을 닫는다.
            if status == 500:

                conn.close()

                self.local.conn = None

        except (OSError, http.client.HTTPException) as error:

            self.local.conn = None

            status = type(error).__name__

        self.results.append((time.perf_counter(), started, status))

    def summary(self, begin: float, end: float) -> dict:

        rows = [row for row in self.results if begin <= row[0] < end]

        latency = metrics.describe([
            done - started for done, started, status in rows if status == 202
        ])

        return {
            "requests_per_second": round(
                (latency["count"] if latency else 0) / (end - begin), 1
            ),
            "latency_ms": latency and {
                key: round(latency[key] * 1000, 1) for key in ("p50", "p95")
            },
            "errors": sum(status != 202 for _, _, status in rows),
            "error_types": dict(Counter(
                str(status) for _, _, status in rows if status != 202
            )),
        }


def stage_api(args) -> None:

    log_dir = new_log_dir("api")

    for level in args.levels:

        point_dir = log_dir / str(level)

        point_dir.mkdir()

        reset(0)

        with running_api(point_dir) as api:

            client = Client()

            stop_event = threading.Event()

            def loop():

                while not stop_event.is_set():
                    client.post()

            threads = [threading.Thread(target=loop) for _ in range(level)]

            for thread in threads:
                thread.start()

            time.sleep(WARMUP)

            with Monitor({"api": [api]}) as monitor:
                time.sleep(args.seconds)

            stop_event.set()

            for thread in threads:
                thread.join()

        record = {
            "stage": "B",
            "concurrency": level,
            "pool_size": os.getenv("API_DB_POOL_SIZE", "default"),
            **monitor.result(),
            **client.summary(monitor.before["at"], monitor.after["at"]),
        }

        save(log_dir, record)

        if must_stop(record):
            break


# 정해진 속도로 요청을 보내고 Worker가 따라오는지 본다.
def stage_combined(args) -> None:

    log_dir = new_log_dir("combined")

    for percent in args.percents:

        rate = args.limit * percent / 100

        point_dir = log_dir / str(percent)

        point_dir.mkdir()

        reset(0)

        with (
            running_workers(args.workers, point_dir) as workers,
            running_api(point_dir) as api,
        ):

            # 빈 큐를 조회하기 시작할 때까지 기다린다.
            time.sleep(2)

            sampler = spawn(
                ["-m", "app.metrics", "sample"], "sampler",
                point_dir, child_env(),
            )

            client = Client()

            total = int(rate * args.seconds)

            # 80개 스레드가 순번을 나눠 예정된 시각에 보낸다.
            begin = time.perf_counter() + 0.2

            def loop(offset):

                for number in range(offset, total, 80):

                    scheduled = begin + number / rate

                    time.sleep(max(scheduled - time.perf_counter(), 0))

                    client.post(scheduled)

            threads = [
                threading.Thread(target=loop, args=(n,)) for n in range(80)
            ]

            with Monitor({"workers": workers, "api": [api]}) as monitor:

                for thread in threads:
                    thread.start()

                time.sleep(args.seconds)

            for thread in threads:
                thread.join()

            stop_all([sampler])

        summary = metrics.summarize(read_worker_events(point_dir))

        queue_events, _ = metrics.parse_lines(
            (point_dir / "sampler.jsonl").read_text().splitlines()
        )

        record = {
            "stage": "C",
            "percent": percent,
            "target_rate": round(rate, 1),
            "workers": args.workers,
            **monitor.result(),
            **client.summary(monitor.before["at"], monitor.after["at"]),
            "wait_ms": summary["wait"] and {
                key: round(summary["wait"][key] * 1000, 1)
                for key in ("p50", "p95")
            },
            "queue": metrics.summarize(queue_events)["queue"],
        }

        save(log_dir, record)

        if must_stop(record):
            break


# ===== 일이 없을 때 =====

# 빈 큐를 확인하는 비용을 잰다.
def stage_idle(args) -> None:

    log_dir = new_log_dir("idle")

    reset(0)

    # 실험 DB의 트랜잭션 수에 섞이지 않도록 다른 DB에서 조회한다.
    with (
        admin_connection() as admin,
        running_workers(args.workers, log_dir) as workers,
    ):

        def snapshot():

            [transactions] = admin.execute(
                """
                SELECT xact_commit + xact_rollback FROM pg_stat_database
                WHERE datname = %s
                """,
                (LOAD_DB,),
            ).fetchone()

            return (
                time.perf_counter(), transactions,
                host_cpu_seconds(), postgres_cpu_seconds(admin),
            )

        # 모두 시작하고 쉬는 시간이 최대로 늘어날 때까지 기다린다.
        time.sleep(8)

        before = snapshot()

        time.sleep(args.seconds)

        after = snapshot()

        exited = sum(p.poll() is not None for p in workers)

    elapsed, transactions, host, postgres = (
        b - a for a, b in zip(before, after)
    )

    save(log_dir, {
        "stage": "idle",
        "workers": args.workers,
        "transactions_per_second": round(transactions / elapsed, 1),
        "cpu": {
            "host": round(host / elapsed, 2),
            "postgres": round(postgres / elapsed, 2),
        },
        "exited_processes": exited,
    })


# 남은 Job이 끝날 때까지 기다린 뒤 Run 상태와 단계 이상을 센다.
def final_state(deadline: float) -> dict:

    with get_connection() as conn:

        conn.autocommit = True

        while time.perf_counter() < deadline:

            [left] = conn.execute(
                """
                SELECT COUNT(*) FROM jobs
                WHERE status IN ('QUEUED', 'RUNNING', 'WAITING_APPROVAL')
                """
            ).fetchone()

            if left == 0:
                break

            time.sleep(0.5)

        statuses = dict(conn.execute(
            "SELECT status, COUNT(*) FROM runs GROUP BY 1"
        ).fetchall())

        [duplicated] = conn.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1 FROM run_steps
                GROUP BY run_id, step_number HAVING COUNT(*) > 1
            ) AS d
            """
        ).fetchone()

        # 저장된 단계 수가 진행한 단계 수와 다른 Run
        [missing] = conn.execute(
            """
            SELECT COUNT(*) FROM runs r
            WHERE r.current_step <> (
                SELECT COUNT(*) FROM run_steps s WHERE s.run_id = r.id
            )
            """
        ).fetchone()

    return {
        "runs": statuses,
        "duplicated_steps": duplicated,
        "missing_steps": missing,
    }


# ===== 반복되는 연결 끊김 =====

# 끊은 연결마다 트랜잭션 도중이었는지 반환한다.
def cut_worker_connections(admin) -> list[bool]:

    return [row[0] for row in admin.execute(
        """
        SELECT state <> 'idle', pg_terminate_backend(pid)
        FROM pg_stat_activity
        WHERE datname = %s AND application_name LIKE 'worker-%%'
        """,
        (LOAD_DB,),
    ).fetchall()]


# 부하 중에 Worker의 DB 연결만 주기적으로 모두 끊는다.
def stage_kill(args) -> None:

    log_dir = new_log_dir("kill")

    reset(0)

    killed = active = 0

    with (
        admin_connection() as admin,
        running_workers(args.workers, log_dir) as workers,
        running_api(log_dir),
    ):

        time.sleep(2)

        client = Client()

        begin = time.perf_counter()

        total = int(args.rate * args.seconds)

        def loop(offset):

            for number in range(offset, total, 20):

                scheduled = begin + number / args.rate

                time.sleep(max(scheduled - time.perf_counter(), 0))

                client.post(scheduled)

        threads = [
            threading.Thread(target=loop, args=(n,)) for n in range(20)
        ]

        for thread in threads:
            thread.start()

        while time.perf_counter() < begin + args.seconds:

            time.sleep(args.interval)

            rows = cut_worker_connections(admin)

            killed += len(rows)

            active += sum(bool(row) for row in rows)

        for thread in threads:
            thread.join()

        outcome = final_state(time.perf_counter() + 90)

        exited = sum(p.poll() is not None for p in workers)

    summary = metrics.summarize(read_worker_events(log_dir))

    save(log_dir, {
        "stage": "kill",
        "workers": args.workers,
        "rate": args.rate,
        "interval": args.interval,
        "killed": killed,
        # 트랜잭션 도중에 끊긴 연결 수
        "killed_in_transaction": active,
        "responses": dict(Counter(
            str(status) for _, _, status in client.results
        )),
        **outcome,
        "outcomes": summary["outcomes"],
        "lease_expirations": summary["lease_expirations"],
        "exited_processes": exited,
    })


# ===== 멈추는 도구 =====

# 11건 중 1건의 도구를 멈추게 하고 나머지 정상 Job이 영향받는지 본다.
def stage_hang(args) -> None:

    log_dir = new_log_dir("hang")

    reset(0)

    with (
        running_workers(args.workers, log_dir, "hang") as workers,
        running_api(log_dir),
    ):

        time.sleep(2)

        client = Client()

        begin = time.perf_counter()

        for number in range(int(args.rate * args.seconds)):

            scheduled = begin + number / args.rate

            time.sleep(max(scheduled - time.perf_counter(), 0))

            client.post(scheduled, "order" if number % 11 == 0 else "payment")

        outcome = final_state(time.perf_counter() + 60)

        with get_connection() as conn:

            by_service = conn.execute(
                """
                SELECT service, status, COUNT(*) FROM runs
                GROUP BY 1, 2 ORDER BY 1, 2
                """
            ).fetchall()

        exited = sum(p.poll() is not None for p in workers)

    save(log_dir, {
        "stage": "hang",
        "workers": args.workers,
        "rate": args.rate,
        "by_service": {
            f"{service} {status}": count
            for service, status, count in by_service
        },
        **outcome,
        "exited_processes": exited,
    })


# ===== DB 접속 중단 =====

def set_outage(admin, blocked: bool) -> None:

    admin.execute(
        f"ALTER DATABASE {LOAD_DB} ALLOW_CONNECTIONS {not blocked}"
    )

    if blocked:

        admin.execute(
            """
            SELECT pg_terminate_backend(pid) FROM pg_stat_activity
            WHERE datname = %s
            """,
            (LOAD_DB,),
        )


# 요청을 계속 보내면서 실험 DB의 접속만 막았다가 푼다.
def stage_outage(args) -> None:

    log_dir = new_log_dir("outage")

    reset(0)

    stop_event = threading.Event()

    health = []

    def watch_health():

        while not stop_event.wait(0.5):

            started = time.perf_counter()

            conn = http.client.HTTPConnection(
                "127.0.0.1", API_PORT, timeout=30
            )

            try:
                conn.request("GET", "/health")
                conn.getresponse().read()
            finally:
                conn.close()

            health.append((started, time.perf_counter() - started))

    client = Client()

    def loop(offset):

        number = offset

        while not stop_event.is_set():

            scheduled = begin + number / args.rate

            if stop_event.wait(max(scheduled - time.perf_counter(), 0)):
                return

            client.post(scheduled)

            number += 80

    with (
        admin_connection() as admin,
        running_workers(args.workers, log_dir) as workers,
        running_api(log_dir) as api,
    ):

        time.sleep(2)

        begin = time.perf_counter()

        threads = [
            threading.Thread(target=loop, args=(n,)) for n in range(80)
        ]

        threads.append(threading.Thread(target=watch_health))

        for thread in threads:
            thread.start()

        try:

            time.sleep(4)

            blocked = time.perf_counter()

            set_outage(admin, True)

            time.sleep(args.seconds)

        finally:

            set_outage(admin, False)

        opened = time.perf_counter()

        opened_at = datetime.now(timezone.utc)

        # 새 요청이 안정된 뒤 멈추고, Lease(30초)가 만료된 Job까지 기다린다.
        time.sleep(8)

        stop_event.set()

        for thread in threads:
            thread.join()

        outcome = final_state(opened + 60)

        exited = sum(p.poll() is not None for p in [*workers, api])

    accepted = sorted(
        done - opened for done, _, status in client.results
        if status == 202 and done > opened
    )

    finished = sorted(
        (datetime.fromisoformat(e["ts"]) - opened_at).total_seconds()
        for e in read_worker_events(log_dir)
        if e["event"] == "job_finished" and e["outcome"] == "completed"
        and datetime.fromisoformat(e["ts"]) > opened_at
    )

    def health_max(start, end):

        rows = [took for at, took in health if start <= at < end]

        return round(max(rows), 2) if rows else None

    save(log_dir, {
        "stage": "outage",
        "workers": args.workers,
        "seconds": args.seconds,
        "rate": args.rate,
        "api_recovery": round(accepted[0], 2) if accepted else None,
        "worker_recovery": round(finished[0], 2) if finished else None,
        "responses": dict(Counter(
            str(status) for _, _, status in client.results
        )),
        "responses_after_5s": dict(Counter(
            str(status) for _, started, status in client.results
            if started > opened + 5
        )),
        **outcome,
        "exited_processes": exited,
        "health_max": {
            "before": health_max(begin, blocked),
            "during": health_max(blocked, opened),
        },
    })


# ===== 섞인 장애 =====

OUTAGE_SECONDS = 10


# 시드가 같으면 같은 시각에 같은 장애를 낸다.
def fault_schedule(rng, seconds: float, faults: list[str]) -> list[tuple]:

    schedule = []

    outage_at = rng.uniform(0.35, 0.55) * seconds

    if "outage" in faults:

        schedule += [
            (outage_at, "outage_start"),
            (outage_at + OUTAGE_SECONDS, "outage_end"),
        ]

    if "cut" in faults:

        schedule += [
            (number * 0.5 + rng.uniform(0, 0.4), "cut")
            for number in range(1, int(seconds / 0.5))
        ]

    if "crash" in faults:

        schedule += [
            (number * 5 + rng.uniform(-1, 1), "crash")
            for number in range(1, int(seconds / 5))
        ]

        # 접속이 막힌 동안에도 한 번은 반드시 종료한다.
        if "outage" in faults:
            schedule.append((outage_at + OUTAGE_SECONDS / 2, "crash"))

    return sorted(schedule)


# Worker가 마지막으로 가져가서 아직 끝내지 않은 Run
def running_run(log_dir: Path, name: str) -> str | None:

    run_id = None

    lines = (log_dir / f"{name}.jsonl").read_text().splitlines()

    for event in metrics.parse_lines(lines)[0]:

        if event["event"] == "job_claimed":
            run_id = event["run_id"]

        elif event["event"] == "job_finished":
            run_id = None

    return run_id


# 대기 중인 승인 요청을 찾아 API로 승인한다. 실패하면 다음 조회 때 다시 한다.
def approve_all(stop_event: threading.Event, responses: Counter) -> None:

    while not stop_event.is_set():

        try:

            with get_connection() as conn:

                conn.autocommit = True

                while not stop_event.wait(0.2):

                    rows = conn.execute(
                        "SELECT id FROM approvals WHERE status = 'PENDING' "
                        "ORDER BY requested_at"
                    ).fetchall()

                    for [approval_id] in rows:

                        responses[approve(approval_id)] += 1

        except psycopg.OperationalError:

            stop_event.wait(0.5)


def approve(approval_id) -> str:

    conn = http.client.HTTPConnection("127.0.0.1", API_PORT, timeout=30)

    try:

        conn.request(
            "POST", f"/approvals/{approval_id}/approve",
            json.dumps({}),
            api_headers("approver"),
        )

        response = conn.getresponse()

        response.read()

        return str(response.status)

    except (OSError, http.client.HTTPException) as error:

        return type(error).__name__

    finally:
        conn.close()


# 실행을 방해한 장애를 (시각, Run, 종류, 재시도 예약 여부)로 모은다.
def find_hits(events, crashes, outages) -> list[tuple]:

    hits = [
        (at, run_id, "crash", False)
        for at, run_id in crashes if run_id is not None
    ]

    for event in events:

        if (
            event["event"] != "job_finished"
            or event["outcome"] in ("completed", "waiting_approval")
        ):
            continue

        at = datetime.fromisoformat(event["ts"])

        if event["error_type"] in ("ToolTimeoutError", "TimeoutError"):
            kind = "hang"

        # 연결을 기다리다 실패한 기록은 접속이 풀린 뒤에도 남는다.
        elif any(
            start <= at and (at - end).total_seconds() < 6
            for start, end in outages
        ):
            kind = "outage"

        else:
            kind = "cut"

        hits.append((at, event["run_id"], kind, event["outcome"] == "retry"))

    return sorted(hits)


# 첫 장애부터 완료까지 걸린 시간을 처음 겪은 장애와 복구 방법별로 나눈다.
def recovery_times(runs: list[dict], hits: list[tuple]) -> dict:

    first = {}

    for at, run_id, kind, retried in hits:
        first.setdefault(run_id, (at, kind, retried))

    groups = {}

    for run in runs:

        if run["status"] != "COMPLETED" or run["failure_count"] == 0:
            continue

        if run["id"] not in first:

            groups.setdefault("unknown", []).append(0.0)

            continue

        at, kind, retried = first[run["id"]]

        took = (run["finished_at"] - at).total_seconds()

        names = ["all", kind]

        if run["failure_count"] == 1:
            names += ["once", "once_retry" if retried else "once_lease"]

        for name in names:
            groups.setdefault(name, []).append(took)

    return {
        name: {
            key: round(value, 1)
            for key, value in metrics.describe(values).items()
        }
        for name, values in sorted(groups.items())
    }


def run_chaos(args, seed: int, log_dir: Path) -> dict:

    log_dir.mkdir()

    reset(0)

    rng = random.Random(seed)

    schedule = fault_schedule(rng, args.seconds, args.faults)

    worker_env = {
        "APPROVAL_LAB": "1",
        "CHAOS_HANG_RATE": "0.03" if "hang" in args.faults else "0",
        # 강제 종료해도 출력이 남게 한다.
        "PYTHONUNBUFFERED": "1",
    }

    names = [f"worker-{n}" for n in range(args.workers)]

    crashes, outages, approvals = [], [], Counter()

    cuts = exited = 0

    client = Client()

    stop_event = threading.Event()

    with (
        admin_connection() as admin,
        running_workers(
            args.workers, log_dir, "chaos", **worker_env
        ) as workers,
        running_api(log_dir) as api,
    ):

        time.sleep(3)

        begin = time.perf_counter()

        total = int(args.rate * args.seconds)

        def loop(offset):

            for number in range(offset, total, 80):

                scheduled = begin + number / args.rate

                time.sleep(max(scheduled - time.perf_counter(), 0))

                client.post(scheduled, ("payment", "order")[number % 2])

        threads = [
            threading.Thread(target=loop, args=(n,)) for n in range(80)
        ]

        approver = threading.Thread(
            target=approve_all, args=(stop_event, approvals)
        )

        for thread in [*threads, approver]:
            thread.start()

        # 실행 중인 Worker를 골라 강제 종료하고 바로 새로 켠다.
        def crash():

            busy = [
                n for n, name in enumerate(names)
                if workers[n].poll() is None and running_run(log_dir, name)
            ]

            n = rng.choice(busy or range(args.workers))

            workers[n].kill()

            workers[n].wait()

            crashes.append((
                datetime.now(timezone.utc), running_run(log_dir, names[n])
            ))

            names[n] = f"worker-{n}-{len(crashes)}"

            workers[n] = spawn_worker(
                names[n], log_dir, "chaos", **worker_env
            )

        try:

            for at, kind in schedule:

                time.sleep(max(begin + at - time.perf_counter(), 0))

                if kind == "cut":
                    cuts += len(cut_worker_connections(admin))

                elif kind == "crash":
                    crash()

                elif kind == "outage_start":

                    blocked_at = datetime.now(timezone.utc)

                    set_outage(admin, True)

                else:

                    set_outage(admin, False)

                    outages.append((blocked_at, datetime.now(timezone.utc)))

            for thread in threads:
                thread.join()

            # Lease 만료(30초)를 여러 번 겪은 Job까지 기다린다.
            final_state(time.perf_counter() + 150)

            exited = sum(p.poll() is not None for p in [*workers, api])

        finally:

            set_outage(admin, False)

            stop_event.set()

            approver.join()

    with get_connection() as conn:

        result = recovery_check.check(conn, client.run_ids)

        runs = recovery_check.load_runs(conn)

    hits = find_hits(read_worker_events(log_dir), crashes, outages)

    # 문제가 있는 Run은 원인을 찾을 수 있게 따로 남긴다.
    with open(log_dir / "problems.jsonl", "w") as file:

        for run in runs:

            if found := recovery_check.problems(run):

                file.write(json.dumps({
                    "problems": found, **run,
                    "hits": [
                        [str(at), kind] for at, run_id, kind, _ in hits
                        if run_id == run["id"]
                    ],
                }, ensure_ascii=False, default=str) + "\n")

    return {
        "stage": "chaos",
        "seed": seed,
        "workers": args.workers,
        "rate": args.rate,
        "faults": args.faults,
        "responses": dict(Counter(
            str(status) for _, _, status in client.results
        )),
        "approval_responses": dict(approvals),
        **result,
        "cut_connections": cuts,
        "crashes": len(crashes),
        # 실행 중인 Job을 실제로 방해한 횟수
        "hits": dict(Counter(kind for _, _, kind, _ in hits)),
        "disrupted_runs": sum(run["failure_count"] > 0 for run in runs),
        # 티켓은 있는데 단계가 저장되지 않아 다시 요청한 횟수
        "tickets_reused": sum(
            path.read_text().count("[TICKET] Existing ticket returned")
            for path in log_dir.glob("worker-*.out")
        ),
        "recovery_seconds": recovery_times(runs, hits),
        "exited_processes": exited,
    }


def stage_chaos(args) -> None:

    log_dir = new_log_dir("chaos")

    for seed in args.seeds:

        save(log_dir, run_chaos(args, seed, log_dir / str(seed)))


def main() -> None:

    # 종료 요청을 받아도 finally에서 자식 프로세스를 정리한다.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    parser = argparse.ArgumentParser(prog="python -m experiments.load_lab")

    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("setup").set_defaults(run=lambda args: setup())

    commands.add_parser("drop").set_defaults(run=lambda args: drop())

    patched = commands.add_parser("patched-worker")
    patched.add_argument(
        "variant", choices=["direct", "no-check", "hang", "chaos"]
    )
    patched.set_defaults(run=lambda args: patched_worker(args.variant))

    workers = commands.add_parser("workers", help="A. Worker 수 늘리기")
    workers.add_argument(
        "--counts", type=int, nargs="+", default=[1, 2, 4, 8, 16, 32, 64]
    )
    workers.set_defaults(run=stage_workers)

    api = commands.add_parser("api", help="B. 동시 요청 늘리기")
    api.add_argument(
        "--levels", type=int, nargs="+", default=[1, 4, 16, 40, 80]
    )
    api.add_argument("--seconds", type=float, default=5)
    api.set_defaults(run=stage_api)

    combined = commands.add_parser("combined", help="C. 함께 늘리기")
    combined.add_argument("--workers", type=int, required=True)
    combined.add_argument("--limit", type=float, required=True)
    combined.add_argument(
        "--percents", type=int, nargs="+", default=[50, 80, 120]
    )
    combined.add_argument("--seconds", type=float, default=12)
    combined.set_defaults(run=stage_combined)

    compare = commands.add_parser("compare", help="D. 한 조건만 바꾸기")
    compare.add_argument("--workers", type=int, required=True)
    compare.add_argument(
        "--variants", nargs="+", default=["direct", "base"],
        choices=["direct", "base", "sync-off", "no-check", "pool-2"],
    )
    compare.set_defaults(run=stage_compare)

    outage = commands.add_parser("outage", help="DB 접속을 막았다가 풀기")
    outage.add_argument("--workers", type=int, required=True)
    outage.add_argument("--seconds", type=float, default=20)
    outage.add_argument("--rate", type=float, default=10)
    outage.set_defaults(run=stage_outage)

    kill = commands.add_parser("kill", help="Worker의 DB 연결을 반복해서 끊기")
    kill.add_argument("--workers", type=int, required=True)
    kill.add_argument("--rate", type=float, default=14)
    kill.add_argument("--interval", type=float, default=0.5)
    kill.add_argument("--seconds", type=float, default=15)
    kill.set_defaults(run=stage_kill)

    hang = commands.add_parser("hang", help="일부 요청의 도구를 멈추기")
    hang.add_argument("--workers", type=int, required=True)
    hang.add_argument("--rate", type=float, default=11)
    hang.add_argument("--seconds", type=float, default=30)
    hang.set_defaults(run=stage_hang)

    chaos = commands.add_parser("chaos", help="네 가지 장애를 섞기")
    chaos.add_argument("--workers", type=int, required=True)
    chaos.add_argument("--seeds", type=int, nargs="+", default=[1])
    chaos.add_argument("--rate", type=float, default=5)
    chaos.add_argument("--seconds", type=float, default=60)
    chaos.add_argument(
        "--faults", nargs="+", default=["cut", "crash", "outage", "hang"],
        choices=["cut", "crash", "outage", "hang", "none"],
    )
    chaos.set_defaults(run=stage_chaos)

    idle = commands.add_parser("idle", help="일이 없을 때 DB 조회 수")
    idle.add_argument("--workers", type=int, required=True)
    idle.add_argument("--seconds", type=float, default=10)
    idle.set_defaults(run=stage_idle)

    for command in (workers, compare):
        command.add_argument("--seconds", type=float, default=5)
        command.add_argument("--jobs", type=int, default=5000)

    args = parser.parse_args()

    args.run(args)


if __name__ == "__main__":
    main()
