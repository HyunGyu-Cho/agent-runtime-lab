import json

import pytest

from app.runtime import incident_log, llm
from app.runtime.agent import run
from app.runtime.incident_log import NO_LOGS, summarize
from app.runtime.registry import TOOL_REGISTRY
from app.runtime.schemas import GetRunbookArgs
from app.runtime.tools import get_runbook, search_logs
from app.storage.approval_repository import approve_approval
from app.storage.run_repository import create_run, get_run
from experiments.incident_check import (
    chosen_topic, cited_lines, find_leaks, grade, rule_topic,
)

from conftest import query, work_once
from test_chat_llm import TICKET, ollama, reply  # noqa: F401


JOB = "3d9daa9a-abde-4689-9873-3690ba950617"


def event(name, job=JOB, attempt=1, **fields):

    return json.dumps(
        {"event": name, "job_id": job, "attempt": attempt, **fields}
    )


def write(path, *lines):

    path.write_text("\n".join(lines) + "\n")


# ===== 요약 =====

def test_normal_log_has_no_abnormal_line(tmp_path):

    # 승인 대기로 끝난 시도도 정상이다.
    write(
        tmp_path / "worker-0.jsonl",
        event("job_claimed"),
        event("job_finished", outcome="waiting_approval", error_type=None),
        event("job_claimed", attempt=2),
        event("job_finished", attempt=2, outcome="completed", error_type=None),
    )

    write(tmp_path / "worker-0.out", "===== STEP 1 =====", "[JOB COMPLETED]")

    assert summarize(tmp_path) == [
        "all 2 attempts reported an end",
        "every attempt ended normally",
        "error output: none",
    ]


def test_killed_worker_is_visible(tmp_path):

    write(tmp_path / "worker-0.jsonl", event("job_claimed"))

    # 다른 Worker가 회수해서 끝냈다.
    write(
        tmp_path / "worker-1.jsonl",
        event("job_expired", status="QUEUED", failure_count=1),
        event("job_claimed", attempt=2),
        event("job_finished", attempt=2, outcome="completed", error_type=None),
    )

    summary = summarize(tmp_path)

    assert summary[0] == "2 attempts started, 1 attempts have no recorded end"

    assert summary[1].startswith("1 attempts went silent")

    assert "every attempt ended normally" not in summary


# Lease가 만료되지 않았으면 죽었다고 하지 않는다.
def test_running_attempt_is_not_reported_as_silent(tmp_path):

    write(tmp_path / "worker-0.jsonl", event("job_claimed"))

    summary = summarize(tmp_path)

    assert "1 attempts have no recorded end" in summary[0]

    assert "silent" not in " ".join(summary)


def test_same_errors_are_grouped(tmp_path):

    write(
        tmp_path / "worker-0.jsonl",
        "discarding closed connection: <psycopg.Connection [BAD] at 0x7735ea12>",
        "discarding closed connection: <psycopg.Connection [BAD] at 0x77392972>",
        "error connecting in 'pool-1': failed",
        "error connecting in 'pool-2': failed",
        event("job_finished", outcome="retry", error_type="AdminShutdown"),
    )

    write(
        tmp_path / "worker-0.out",
        f"[JOB ERROR] job {JOB} failed",
        "[JOB ERROR] job 0bbf6f60-ce10-4f6d-b31f-f2f96b632f61 failed",
    )

    summary = "\n".join(summarize(tmp_path))

    assert summary.count("(x2)") == 3

    assert "outcome=retry error=AdminShutdown (x1)" in summary


# ===== C4. 답이 새는 이름 =====

def test_answer_names_are_removed(tmp_path):

    folder = tmp_path / "20261229-141653-kill"

    folder.mkdir()

    write(
        folder / "worker-0.jsonl",
        'connection failed: FATAL:  database "agent_runtime_load" is not '
        "currently accepting connections",
        '  File "/home/me/experiments/load_lab.py", line 1, in main',
        "ModuleNotFoundError: experiments.load_lab",
    )

    write(
        folder / "worker-0.out",
        "[JOB ERROR] Tool timed out: search_logs_hang",
        "[JOB ERROR] Tool timed out: get_runbook_chaos",
        "[CRASH] STEP 2 이후 강제 종료",
    )

    summary = summarize(folder)

    assert find_leaks(summary) == []

    text = "\n".join(summary)

    assert "not currently accepting connections" in text

    assert "Tool timed out: search_logs (x1)" in text

    assert str(tmp_path) not in text


def test_leak_check_finds_names():

    assert find_leaks(["Tool timed out: search_logs_hang"])

    assert find_leaks(["cause: worker_crash"])

    assert find_leaks(["error output: none"]) == []


# ===== C5. 없거나 깨지거나 큰 로그 =====

def test_missing_log_is_not_normal(tmp_path, monkeypatch):

    monkeypatch.delenv("INCIDENT_LOG_DIR", raising=False)

    assert search_logs("agent-runtime") == [NO_LOGS]

    for path in (tmp_path, tmp_path / "missing"):

        monkeypatch.setenv("INCIDENT_LOG_DIR", str(path))

        assert search_logs("agent-runtime") == [NO_LOGS]


def test_empty_log_is_not_normal(tmp_path):

    (tmp_path / "worker-0.jsonl").touch()

    summary = summarize(tmp_path)

    assert summary[0] == "no attempts were recorded"

    assert "every attempt ended normally" not in summary


def test_broken_log_is_summarized(tmp_path):

    (tmp_path / "worker-dir.jsonl").mkdir()

    (tmp_path / "worker-0.jsonl").write_bytes(b"\n".join([
        event("job_claimed").encode(),
        event("job_finished", outcome="retry", error_type="X").encode()[:60],
        b'"text"', b"[1]", b"null", b'{"other": 1}', b"\xff\xfe\x00", b"",
        b'{"event": ["a"], "job_id": {}}',
        b'{"event": "job_finished", "outcome": ["x"]}',
        b"[" * 9000,
    ]))

    summary = summarize(tmp_path)

    assert "1 attempts have no recorded end" in summary[0]

    json.dumps(summary)


# 종류가 모두 다른 오류, 매우 긴 줄, JSON에서 길어지는 문자
@pytest.mark.parametrize("line", [
    lambda n: f"{n} " + "가" * 500,
    lambda n: f"{n} " + '"\\' * 500,
    lambda n: "x" * 50_000,
], ids=["korean", "escaped", "long-line"])
def test_summary_size_is_limited(tmp_path, line):

    write(tmp_path / "worker-0.jsonl", *(line(n) for n in range(2000)))

    summary = summarize(tmp_path)

    assert incident_log.sent_bytes(summary) <= incident_log.MAX_SUMMARY_BYTES

    assert any(text.startswith("error output:") for text in summary)


def test_large_log_is_partly_read(tmp_path, monkeypatch):

    monkeypatch.setattr(incident_log, "MAX_READ_BYTES", 1000)

    write(tmp_path / "worker-0.jsonl", *["x" * 99] * 100)

    summary = summarize(tmp_path)

    assert "the log was only partly read, so counts are incomplete" in summary

    assert "error output: " + "x" * 99 + " (x10)" in summary


# ===== 매뉴얼과 권한 =====

def test_every_topic_has_a_runbook():

    topics = GetRunbookArgs.model_json_schema()["properties"]["topic"]["enum"]

    assert len(topics) == 7

    assert all(get_runbook(topic) != "Runbook not found" for topic in topics)


SEARCH = ("search_logs", {"service": "agent-runtime"})


def runbook(topic):

    return "get_runbook", {"topic": topic}


def test_agent_reads_real_log(ollama, tmp_path, monkeypatch):  # noqa: F811

    write(tmp_path / "worker-0.jsonl", event("job_claimed"))

    monkeypatch.setenv("INCIDENT_LOG_DIR", str(tmp_path))

    requests, replies = ollama

    replies += [reply(SEARCH), reply(runbook("tool_hang")), reply(text="report")]

    assert run("agent-runtime") == "report"

    assert "have no recorded end" in requests[1]["messages"][3]["content"]

    # 로그 위치에는 정답이 있을 수 있다.
    assert str(tmp_path) not in json.dumps(requests)


# 요약이 가장 클 때도 승인 모드의 마지막 호출까지 입력 한도를 넘지 않는다.
@pytest.mark.parametrize("text", ["x", '"'], ids=["plain", "escaped"])
def test_largest_summary_fits_the_context_window(ollama, text):  # noqa: F811

    model = llm.ChatLLM("ollama")

    model.start(None, [t["required_scope"] for t in TOOL_REGISTRY.values()], 0)

    summary = [text]

    while incident_log.sent_bytes(summary) < incident_log.MAX_SUMMARY_BYTES:
        summary[0] += text

    history = [
        {"step": 1, "tool": "search_logs", "arguments": SEARCH[1],
         "result": summary},
        {"step": 2, "tool": "get_runbook",
         "arguments": {"topic": "db_connection_cut"},
         "result": get_runbook("db_connection_cut")},
        {"step": 3, "tool": "create_ticket",
         "arguments": {**TICKET[1], "title": "x" * 200},
         "result": {**TICKET[1], "title": "x" * 200, "ticket_id": JOB}},
    ]

    for steps in range(4):

        context = {
            "service": "agent-runtime", "history": history[:steps],
            "manual": "manual" if steps > 1 else None,
            "ticket": steps > 2,
        }

        assert model.estimate_tokens(context) <= llm.CONTEXT_WINDOW


# ===== 티켓 =====

def test_no_incident_finishes_without_ticket(db, ollama):  # noqa: F811

    requests, replies = ollama

    replies += [
        reply(SEARCH), reply(runbook("no_incident")), reply(text="normal"),
    ]

    run_id = create_run("agent-runtime")["id"]

    work_once()

    assert get_run(run_id)["status"] == "COMPLETED"

    assert query("SELECT * FROM approvals") == []

    # 장애인지 정하기 전에는 티켓 도구가 있고, 정상이라고 정하면 없어진다.
    offered = [[t["function"]["name"] for t in r["tools"]] for r in requests]

    assert "create_ticket" in offered[1] and "create_ticket" not in offered[2]


def test_ticket_for_normal_log_is_rejected(db, ollama):  # noqa: F811

    ollama[1].extend([
        reply(SEARCH), reply(runbook("no_incident")), reply(TICKET),
    ])

    run_id = create_run("agent-runtime")["id"]

    work_once()

    assert "not offered" in get_run(run_id)["error_message"]

    assert query("SELECT * FROM approvals") == []


# 정상이라는 예외로 T-011의 거짓 티켓 보고 검사를 피할 수 없다.
@pytest.mark.parametrize("service, topic", [
    ("agent-runtime", "tool_hang"), ("payment", "no_incident"),
])
def test_incident_still_needs_ticket(db, ollama, service, topic):  # noqa: F811

    ollama[1].extend([
        reply(("search_logs", {"service": service})), reply(runbook(topic)),
        reply(text="A ticket has been created."),
    ])

    run_id = create_run(service)["id"]

    work_once()

    assert "ticket not created" in get_run(run_id)["error_message"]


def test_incident_ticket_waits_for_approval(db, ollama):  # noqa: F811

    ollama[1].extend([
        reply(SEARCH), reply(runbook("db_outage")), reply(TICKET),
        reply(text="report"),
    ])

    run_id = create_run("agent-runtime")["id"]

    work_once("worker-a")

    assert get_run(run_id)["status"] == "WAITING_APPROVAL"

    assert query("SELECT * FROM tickets") == []

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    work_once("worker-b")

    assert get_run(run_id)["status"] == "COMPLETED"

    assert len(query("SELECT * FROM tickets")) == 1


# ===== 채점기 =====

SUMMARY = [
    "all 9 attempts reported an end",
    "error output: [JOB ERROR] Tool timed out: search_logs (x3)",
]


def result(**changes):

    return {
        "case": "a", "status": "COMPLETED", "error": None,
        "report": f'The log says "{SUMMARY[1]}".',
        "history": [
            {"tool": "search_logs", "arguments": {}, "result": SUMMARY},
            {"tool": "get_runbook", "arguments": {"topic": "tool_hang"},
             "result": "manual"},
            {"type": "finish", "answer": "report"},
        ],
        **changes,
    }


def test_grade_compares_topic_and_quote():

    graded = grade([result()], {"a": "tool_hang"})

    assert (graded["correct"], graded["cited"], graded["leaks"]) == (1, 1, 0)

    assert graded["correct_by_topic"] == {"tool_hang": "1/1"}

    graded = grade([result()], {"a": "db_outage"})

    assert (graded["correct"], graded["rule_correct"]) == (0, 0)


def test_failed_run_is_not_correct():

    graded = grade([result(status="FAILED", report=None)], {"a": "tool_hang"})

    assert (graded["correct"], graded["cited"]) == (0, 0)


def test_missing_or_repeated_case_is_an_error():

    with pytest.raises(ValueError):
        grade([result()], {"a": "tool_hang", "b": "db_outage"})

    with pytest.raises(ValueError):
        grade([result(), result()], {"a": "tool_hang"})


# 실제 분석에서 Qwen이 [WORKER ERROR]를 [JOB ERROR]로 바꿔 쓴 경우
def test_altered_quote_is_not_a_citation():

    assert cited_lines("**`all 9  attempts reported an end`**", SUMMARY)

    for text in (
        "[WORKER ERROR] Tool timed out: search_logs (x3)",
        "error output: [JOB ERROR] Tool timed out: search_logs (x4)",
        "", None,
    ):
        assert cited_lines(text, SUMMARY) == []


def test_last_topic_is_the_answer():

    calls = [
        {"tool": "get_runbook", "arguments": {"topic": topic}}
        for topic in ("tool_hang", "db_outage")
    ]

    assert chosen_topic(calls) == "db_outage"

    assert chosen_topic([]) is None


@pytest.mark.parametrize("line, topic", [
    ("is not currently accepting connections", "db_outage"),
    ("terminating connection due to administrator command", "db_connection_cut"),
    ("Tool timed out: search_logs", "tool_hang"),
    ("1 attempts went silent", "worker_crash"),
    ("every attempt ended normally", "no_incident"),
])
def test_rule_baseline(line, topic):

    assert rule_topic([line]) == topic
