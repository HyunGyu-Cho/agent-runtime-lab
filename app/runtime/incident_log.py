import json
import re

from collections import Counter
from pathlib import Path


# LLM 입력 한도(8,192바이트) 안에 대화 전체가 들어가도록 요약을 제한한다.
MAX_SUMMARY_BYTES = 3000

# 도구 제한 시간 안에 끝나도록 읽는 양을 제한한다.
MAX_READ_BYTES = 20_000_000

MAX_LINE_BYTES = 10_000

MAX_MESSAGES = 6

MAX_MESSAGE_CHARS = 200

# 종류가 계속 늘어나는 로그가 메모리를 채우지 않게 한다.
MAX_GROUPS = 1000

NO_LOGS = "no worker log was found, so the state of the service is unknown"

ERROR_TAGS = ("[JOB ERROR]", "[WORKER ERROR]", "[HEARTBEAT ERROR]")

# 같은 오류가 한 줄로 묶이고, 실험에서 붙인 이름이 원인을 알려 주지 않게 한다.
REPLACEMENTS = [
    (re.compile(r"[\x00-\x1f\x7f]+"), " "),
    (re.compile(r"\b[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"), "<id>"),
    (re.compile(r"\b0x[0-9a-fA-F]+"), "<address>"),
    (re.compile(r"\bpool-\d+"), "pool"),
    (re.compile(r'database "[^"]*"'), "database <name>"),
    (re.compile(r"\b(search_logs|get_runbook|create_ticket)_\w+"), r"\1"),
    (re.compile(r"\bexperiments[./]\S+"), "<module>"),
    (re.compile(r"(?<![\w/])/[^\s\"']+"), "<path>"),
]


def clean(text: str) -> str:

    for pattern, replacement in REPLACEMENTS:
        text = pattern.sub(replacement, text)

    text = text.strip()

    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS] + "..."

    return text


# 도구 결과는 JSON 문자열이 되어 요청 JSON에 다시 들어간다.
def sent_bytes(summary: list[str]) -> int:

    text = json.dumps(summary, ensure_ascii=False)

    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


class LogReader:

    def __init__(self):

        self.left = MAX_READ_BYTES

        self.truncated = False

    # 한 줄이 매우 길어도 나눠 읽어 메모리에 모두 올리지 않는다.
    def lines(self, path: Path):

        try:

            with open(path, "rb") as file:

                while line := file.readline(MAX_LINE_BYTES):

                    self.left -= len(line)

                    if self.left < 0:

                        self.truncated = True

                        return

                    yield line.decode("utf-8", errors="replace")

        # 읽을 수 없는 파일은 건너뛰되 일부만 읽었다고 알린다.
        except OSError:

            self.truncated = True


# JSON 이벤트면 dict, 아니면 None
def parse_event(line: str) -> dict | None:

    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None

    return event if isinstance(event, dict) and "event" in event else None


# Worker 로그를 원인 판단에 필요한 건수와 대표 오류로 줄인다.
def summarize(log_dir: str | Path | None) -> list[str]:

    if not log_dir:
        return [NO_LOGS]

    # 이름이 같은 폴더 등은 제외한다.
    event_files, output_files = (
        [p for p in sorted(Path(log_dir).glob(pattern)) if p.is_file()]
        for pattern in ("worker*.jsonl", "worker*.out")
    )

    if not event_files and not output_files:
        return [NO_LOGS]

    reader = LogReader()

    started, ended, expired = set(), set(), set()

    abnormal, messages = Counter(), Counter()

    def add(counter: Counter, text: str) -> None:

        if text and (text in counter or len(counter) < MAX_GROUPS):
            counter[text] += 1

    for path in event_files:

        for line in reader.lines(path):

            event = parse_event(line)

            if event is None:

                add(messages, clean(line))

                continue

            attempt = (str(event.get("job_id")), str(event.get("attempt")))

            if event["event"] == "job_claimed":

                started.add(attempt)

            elif event["event"] == "job_finished":

                ended.add(attempt)

                # 승인 대기도 정상적으로 끝난 시도다.
                if event.get("outcome") not in ("completed", "waiting_approval"):

                    add(abnormal, clean(
                        f"outcome={event.get('outcome')} "
                        f"error={event.get('error_type')}"
                    ))

            elif event["event"] == "job_expired":

                expired.add((
                    str(event.get("job_id")), str(event.get("failure_count"))
                ))

    for path in output_files:

        for line in reader.lines(path):

            if line.startswith(ERROR_TAGS):
                add(messages, clean(line))

    unfinished = started - ended

    expired_jobs = {job_id for job_id, _ in expired}

    # 멈춘 도구는 Heartbeat가 계속되어 Lease가 만료되지 않는다.
    vanished = sum(job_id in expired_jobs for job_id, _ in unfinished)

    # 0건인 문제를 적으면 모델이 문제가 있었다고 잘못 읽는다.
    if unfinished:

        result = [
            f"{len(started)} attempts started, "
            f"{len(unfinished)} attempts have no recorded end"
        ]

    elif started:

        result = [f"all {len(started)} attempts reported an end"]

    else:

        result = ["no attempts were recorded"]

    if vanished:

        result.append(
            f"{vanished} attempts went silent: no end, no error, "
            "and heartbeats stopped until the lease expired"
        )

    result += [
        f"attempt ended abnormally: {text} (x{count})"
        for text, count in abnormal.most_common(MAX_MESSAGES)
    ]

    if expired:
        result.append(f"lease expired: job recovered (x{len(expired)})")

    if reader.truncated:
        result.append("the log was only partly read, so counts are incomplete")

    if started and not (unfinished or abnormal or expired):
        result.append("every attempt ended normally")

    if messages:

        result += [
            f"error output: {text} (x{count})"
            for text, count in messages.most_common(MAX_MESSAGES)
        ]

    else:

        result.append("error output: none")

    kept = []

    for line in result:

        if sent_bytes([*kept, line]) > MAX_SUMMARY_BYTES:
            break

        kept.append(line)

    return kept
