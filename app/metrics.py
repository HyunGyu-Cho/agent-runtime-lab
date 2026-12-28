import argparse
import json
import math
import signal
import sys
import time

from pathlib import Path
from uuid import uuid4

from app.events import emit
from app.storage.database import get_connection


# 집계에 사용하는 이벤트별 필수 값
REQUIRED_FIELDS = {
    "job_claimed": {
        "wait_seconds": (int, float),
    },
    "job_finished": {
        "run_id": str,
        "outcome": str,
        "processing_seconds": (int, float),
    },
    "job_expired": {
        "run_id": str,
        "status": str,
    },
    "db_connections": {
        "sampler_id": str,
        "connections": int,
        "max_connections": int,
        "sessions": int,
    },
    "job_queue": {
        "queued_jobs": int,
    },
}


# ===== DB 연결 수 수집 =====

# 수집 전용 연결 생성
def open_sampler():

    conn = get_connection()

    conn.autocommit = True

    # 수집기 자신의 연결을 첫 표본 전에 누적값에 반영한다.
    conn.execute("SELECT pg_stat_force_next_flush()")

    conn.execute("SELECT 1")

    return conn


# 현재 연결 수와 누적 연결 수 조회
def sample(conn) -> dict:

    row = conn.execute(
        """
        SELECT
            (
                SELECT COUNT(*)
                FROM pg_stat_activity
                WHERE datname = current_database()
                  AND backend_type = 'client backend'
                  AND pid <> pg_backend_pid()
            ),
            current_setting('max_connections')::int,
            (
                SELECT sessions
                FROM pg_stat_database
                WHERE datname = current_database()
            )
        """
    ).fetchone()

    return {
        "connections": row[0],
        "max_connections": row[1],
        "sessions": row[2],
    }


# 아직 Worker가 가져가지 않은 Job 수 조회
def count_queued_jobs(conn) -> int:

    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE status = 'QUEUED'"
    ).fetchone()[0]


# 표본 하나 기록
def record_sample(conn, sampler_id: str) -> None:

    emit("db_connections", sampler_id=sampler_id, **sample(conn))

    emit(
        "job_queue",
        sampler_id=sampler_id,
        queued_jobs=count_queued_jobs(conn),
    )


# 중지할 때까지 주기적으로 기록하고, 끝낼 때 한 번 더 기록
def run_sampler(interval: float) -> None:

    stopped = False

    # 조회 도중 중단되지 않도록 예외 대신 표시만 남긴다.
    def stop(signum, frame):

        nonlocal stopped

        stopped = True

    signal.signal(signal.SIGINT, stop)

    signal.signal(signal.SIGTERM, stop)

    sampler_id = str(uuid4())

    with open_sampler() as conn:

        while not stopped:

            record_sample(conn, sampler_id)

            wake_at = time.monotonic() + interval

            # 주기가 길어도 종료 요청에 바로 반응하도록 나눠서 기다린다.
            while not stopped:

                remaining = wake_at - time.monotonic()

                if remaining <= 0:
                    break

                time.sleep(min(remaining, 0.1))

        record_sample(conn, sampler_id)


# ===== 집계 =====

def is_valid(record) -> bool:

    if not isinstance(record, dict):
        return False

    name = record.get("event")

    if not isinstance(name, str) or name not in REQUIRED_FIELDS:
        return False

    return all(
        isinstance(record.get(field), types)
        for field, types in REQUIRED_FIELDS[name].items()
    )


# 측정 이벤트와 건너뛴 줄 수 반환
def parse_lines(lines) -> tuple[list[dict], int]:

    events = []

    skipped = 0

    for line in lines:

        if not line.strip():
            continue

        try:
            record = json.loads(line)
        except ValueError:
            record = None

        if is_valid(record):
            events.append(record)
        else:
            skipped += 1

    return events, skipped


# 건수, p50, p95, 최댓값 (nearest-rank: 실제 관측값만 사용)
def describe(values: list[float]) -> dict | None:

    if not values:
        return None

    ordered = sorted(values)

    def percentile(percent):

        return ordered[math.ceil(len(ordered) * percent / 100) - 1]

    return {
        "count": len(ordered),
        "p50": percentile(50),
        "p95": percentile(95),
        "max": ordered[-1],
    }


def summarize_connections(events: list[dict]) -> dict | None:

    if not events:
        return None

    sessions = {}

    for event in events:
        sessions.setdefault(event["sampler_id"], []).append(event["sessions"])

    return {
        "samples": len(events),
        "peak": max(event["connections"] for event in events),
        "limit": events[-1]["max_connections"],
        "new": sum(max(s) - min(s) for s in sessions.values()),
    }


def summarize_queue(events: list[dict]) -> dict | None:

    if not events:
        return None

    counts = [event["queued_jobs"] for event in events]

    return {
        "peak": max(counts),
        "last": counts[-1],
    }


def summarize(events: list[dict]) -> dict:

    by_name = {name: [] for name in REQUIRED_FIELDS}

    for event in events:
        by_name[event["event"]].append(event)

    finished = by_name["job_finished"]
    expired = by_name["job_expired"]

    outcomes = {}

    for event in finished:
        outcomes[event["outcome"]] = outcomes.get(event["outcome"], 0) + 1

    completed = {
        e["run_id"] for e in finished if e["outcome"] == "completed"
    }

    # 마지막 Lease 만료로 끝난 Run도 실패에 포함한다.
    failed = {
        e["run_id"] for e in finished if e["outcome"] == "failed"
    } | {
        e["run_id"] for e in expired if e["status"] == "FAILED"
    }

    total = len(completed) + len(failed)

    return {
        "wait": describe([
            e["wait_seconds"] for e in by_name["job_claimed"]
        ]),
        # 소유권을 잃거나 저장하지 못한 시도는 처리 시간에서 제외한다.
        "processing": describe([
            e["processing_seconds"]
            for e in finished
            if e["outcome"] in ("completed", "failed", "waiting_approval")
        ]),
        "outcomes": outcomes,
        "completed_runs": len(completed),
        "failed_runs": len(failed),
        "failure_rate": len(failed) / total if total else None,
        "lease_expirations": len(expired),
        "db": summarize_connections(by_name["db_connections"]),
        "queue": summarize_queue(by_name["job_queue"]),
    }


def format_stats(stats: dict | None) -> str:

    if stats is None:
        return "N/A"

    return (
        f"{stats['count']}건 · p50 {stats['p50']:.3f}초 · "
        f"p95 {stats['p95']:.3f}초 · 최대 {stats['max']:.3f}초"
    )


def format_report(summary: dict, skipped: int) -> str:

    rate = summary["failure_rate"]

    if rate is None:
        rate_text = "N/A (끝난 Run 없음)"
    else:
        rate_text = (
            f"{rate:.1%} (실패 {summary['failed_runs']} / "
            f"종료 {summary['completed_runs'] + summary['failed_runs']})"
        )

    db = summary["db"]

    if db is None:
        db_text = "N/A (수집 기록 없음)"
    else:
        db_text = (
            f"최대 동시 {db['peak']}개 / 한도 {db['limit']}개 · "
            f"신규 {db['new']}회 · 표본 {db['samples']}개"
        )

    queue = summary["queue"]

    if queue is None:
        queue_text = "N/A (수집 기록 없음)"
    else:
        queue_text = f"마지막 {queue['last']}건 · 최대 {queue['peak']}건"

    outcomes = ", ".join(
        f"{name} {count}"
        for name, count in sorted(summary["outcomes"].items())
    )

    return "\n".join([
        f"대기 시간: {format_stats(summary['wait'])}",
        f"대기 중인 Job: {queue_text}",
        f"처리 시간: {format_stats(summary['processing'])}",
        f"실패율: {rate_text}",
        f"DB 연결: {db_text}",
        f"시도 결과: {outcomes or 'N/A'}",
        f"Lease 만료: {summary['lease_expirations']}회",
        f"건너뛴 줄: {skipped}",
    ])


def positive_float(value: str) -> float:

    number = float(value)

    if not (math.isfinite(number) and number > 0):
        raise argparse.ArgumentTypeError("0보다 큰 값이어야 합니다")

    return number


def main(argv: list[str] | None = None) -> None:

    parser = argparse.ArgumentParser(prog="python -m app.metrics")

    commands = parser.add_subparsers(dest="command", required=True)

    sample_parser = commands.add_parser(
        "sample", help="DB 연결 수와 대기 중인 Job 수를 주기적으로 기록"
    )

    sample_parser.add_argument(
        "--interval", type=positive_float, default=0.5
    )

    report_parser = commands.add_parser(
        "report", help="로그 파일을 합쳐 지표 출력"
    )

    report_parser.add_argument("files", nargs="+", type=Path)

    args = parser.parse_args(argv)

    if args.command == "sample":

        run_sampler(args.interval)

        return

    lines = []

    for path in args.files:

        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as error:
            sys.exit(f"로그를 읽을 수 없습니다: {error}")

        lines.extend(text.splitlines())

    events, skipped = parse_lines(lines)

    print(format_report(summarize(events), skipped))


if __name__ == "__main__":
    main()
