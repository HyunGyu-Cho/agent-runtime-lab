import json

from uuid import uuid4

import pytest

from app.runtime import llm
from app.runtime.registry import TOOL_REGISTRY
from app.runtime.tool_process import ToolTimeoutError
from app.runtime.tools import get_runbook
from app.storage.approval_repository import approve_approval, reject_approval
from app.storage.recovery_repository import list_failed_runs, requeue_runs
from app.storage.run_repository import create_run, get_run

from conftest import expire_lease, query, request_ticket_approval, work_once
from test_chat_llm import TICKET, ollama, reply  # noqa: F401


SEARCH = ("search_logs", {"service": "agent-runtime"})

HANG = ("get_runbook", {"topic": "tool_hang"})

LIST = ("list_failed_runs", {})


def choose(*numbers):

    return ("requeue_runs", {"numbers": list(numbers)})


# 도구 시간 초과로 재시도 한도까지 실패한 작업. attempts는 3번 가져간 값이다.
def failed_run(service="order", error="Tool timed out: search_logs", count=3):

    run_id = create_run(service)["id"]

    query(
        """
        UPDATE jobs SET status = 'FAILED', failure_count = %s, attempts = 3
        WHERE run_id = %s RETURNING id
        """,
        count, run_id,
    )

    query(
        """
        UPDATE runs SET status = 'FAILED', error_message = %s
        WHERE id = %s RETURNING id
        """,
        error, run_id,
    )

    return run_id


def snapshot():

    return query(
        "SELECT r.*, j.status AS job, j.failure_count, j.attempts, "
        "j.updated_at AS job_updated FROM runs r JOIN jobs j ON j.run_id = r.id "
        "WHERE r.service <> 'agent-runtime' ORDER BY r.id"
    )


# 분석을 시작해 승인 요청까지 진행한다.
def propose(ollama, *numbers):  # noqa: F811

    ollama[1].extend([
        reply(SEARCH), reply(HANG), reply(LIST), reply(choose(*numbers)),
    ])

    run_id = create_run("agent-runtime")["id"]

    work_once("analyst")

    return run_id


# ===== 제안과 승인 =====

def test_approved_runs_are_requeued(db, ollama):  # noqa: F811

    first, second = failed_run(), failed_run()

    before = snapshot()

    run_id = propose(ollama, 1, 2)

    assert get_run(run_id)["status"] == "WAITING_APPROVAL"

    # 승인자는 번호가 아니라 실제 ID를 본다.
    [approval] = query("SELECT * FROM approvals")

    assert approval["arguments"] == {"run_ids": [str(first), str(second)]}

    # C2. 승인 전에는 아무것도 바뀌지 않는다.
    assert snapshot() == before

    approve_approval(approval["id"], "tester")

    ollama[1].append(reply(text="report"))

    # 재실행된 작업과 섞이지 않게 분석이 끝날 때까지만 실행한다.
    work_once("analyst")

    assert get_run(run_id)["result"] == "report"

    assert [
        (r["status"], r["job"], r["failure_count"], r["attempts"], r["error_message"])
        for r in snapshot()
    ] == [("QUEUED", "QUEUED", 0, 3, None)] * 2


def test_rejection_changes_nothing(db, ollama):  # noqa: F811

    failed_run()

    before = snapshot()

    propose(ollama, 1)

    [approval] = query("SELECT * FROM approvals")

    reject_approval(approval["id"], "tester", "no")

    assert work_once() is None

    assert snapshot() == before

    assert query("SELECT * FROM recoveries") == []


# LLM에는 번호만 보여 주고, 지난 대화도 같은 모양으로 되돌린다.
def test_llm_sees_numbers_only(db, ollama):  # noqa: F811

    requests, replies = ollama

    target = str(failed_run())

    propose(ollama, 1)

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    replies.append(reply(text="report"))

    work_once()

    assert target not in json.dumps(requests)

    # 예시가 빠지면 Qwen이 빈 답을 돌려준다.
    assert '{"numbers": [1]}' in requests[3]["messages"][-1]["content"]

    calls = [m for m in requests[4]["messages"] if m.get("tool_calls")]

    function = calls[-1]["tool_calls"][0]["function"]

    assert json.loads(function["arguments"]) == {"numbers": [1]}

    offered = [[t["function"]["name"] for t in r["tools"]] for r in requests]

    # 원인을 고르기 전에는 다른 원인과 요청이 같다.
    assert offered[0] == offered[1] == [
        "search_logs", "get_runbook", "create_ticket",
    ]

    assert offered[2][2:] == ["list_failed_runs"]
    assert offered[3][2:] == ["requeue_runs"]
    assert offered[4][2:] == []


@pytest.mark.parametrize("arguments", [
    {"numbers": [2]}, {"numbers": [0]}, {"numbers": [1, 1]}, {"numbers": []},
    {"numbers": ["1"]}, {"run_ids": [str(uuid4())]}, {},
], ids=["unlisted", "zero", "twice", "empty", "text", "ids", "missing"])
def test_bad_choice_is_rejected(db, ollama, arguments):  # noqa: F811

    failed_run()

    before = snapshot()

    ollama[1].extend([
        reply(SEARCH), reply(HANG), reply(LIST),
        reply(("requeue_runs", arguments)),
    ])

    run_id = create_run("agent-runtime")["id"]

    work_once()

    run = get_run(run_id)

    assert run["status"] == "FAILED"

    if arguments.get("numbers") in ([2], [0]):
        assert "run not listed" in run["error_message"]

    assert query("SELECT * FROM approvals") == []

    assert snapshot() == before


def test_report_without_recovery_is_rejected(db, ollama):  # noqa: F811

    failed_run()

    ollama[1].extend([
        reply(SEARCH), reply(HANG), reply(LIST), reply(text="All jobs were rerun."),
    ])

    run_id = create_run("agent-runtime")["id"]

    work_once()

    assert "requeue_runs not called" in get_run(run_id)["error_message"]


# 되살릴 작업이 없으면 전처럼 티켓을 만든다.
def test_ticket_is_used_when_nothing_failed(db, ollama):  # noqa: F811

    ollama[1].extend([reply(SEARCH), reply(HANG), reply(LIST), reply(TICKET)])

    create_run("agent-runtime")

    work_once()

    [approval] = query("SELECT * FROM approvals")

    assert approval["tool_name"] == "create_ticket"


# ===== 권한 =====

# C7. 다른 원인이면 재실행 도구를 주지 않는다.
@pytest.mark.parametrize("service, topic", [
    ("agent-runtime", "db_connection_cut"), ("agent-runtime", "db_outage"),
    ("agent-runtime", "worker_crash"), ("agent-runtime", "no_incident"),
    ("payment", "tool_hang"),
])
@pytest.mark.parametrize("call", [LIST, choose(1)], ids=["list", "requeue"])
def test_other_causes_cannot_requeue(db, ollama, service, topic, call):  # noqa: F811

    failed_run()

    before = snapshot()

    ollama[1].extend([
        reply(("search_logs", {"service": service})),
        reply(("get_runbook", {"topic": topic})), reply(call),
    ])

    run_id = create_run(service)["id"]

    work_once()

    assert "not offered" in get_run(run_id)["error_message"]

    assert [r for r in snapshot() if r["id"] != run_id] == before


def test_no_recovery_without_approval_mode(db, ollama, monkeypatch):  # noqa: F811

    monkeypatch.setenv("APPROVAL_LAB", "0")

    failed_run()

    ollama[1].extend([reply(SEARCH), reply(HANG), reply(LIST)])

    run_id = create_run("agent-runtime")["id"]

    work_once()

    assert "not offered" in get_run(run_id)["error_message"]


# ===== 저장소 =====

def test_list_contains_only_recoverable_runs(db):

    failed_run(error="Database connection failed")
    failed_run(count=2)
    create_run("payment")

    expected = [str(failed_run()) for _ in range(12)]

    listed = list_failed_runs()

    assert listed["total"] == 12

    assert [run["number"] for run in listed["runs"]] == list(range(1, 11))

    assert [run["run_id"] for run in listed["runs"]] == expected[:10]


# C4. 하나라도 되살릴 수 없으면 전체를 거부한다.
@pytest.mark.parametrize("bad", [
    "completed", "cancelled", "queued", "below-limit", "other-error", "missing",
])
def test_mixed_request_is_rejected_as_a_whole(db, bad):

    good = failed_run()

    if bad == "missing":
        other = uuid4()

    elif bad == "below-limit":
        other = failed_run(count=2)

    elif bad == "other-error":
        other = failed_run(error="Step budget exceeded")

    else:

        other = failed_run()

        for table, column in (("runs", "id"), ("jobs", "run_id")):

            query(
                f"UPDATE {table} SET status = %s WHERE {column} = %s RETURNING id",
                bad.upper(), other,
            )

    before = snapshot()

    with pytest.raises(ValueError, match="not recoverable"):
        requeue_runs("key", [str(good), str(other)])

    assert snapshot() == before

    assert query("SELECT * FROM recoveries") == []


# C3. 같은 승인으로 다시 실행돼도 그사이 또 실패한 작업을 되살리지 않는다.
def test_same_key_requeues_once(db):

    run_id = str(failed_run())

    requeue_runs("key", [run_id])

    query("UPDATE jobs SET status = 'FAILED', failure_count = 3 RETURNING id")

    query(
        "UPDATE runs SET status = 'FAILED', "
        "error_message = 'Tool timed out: search_logs' RETURNING id"
    )

    before = snapshot()

    requeue_runs("key", [run_id])

    assert snapshot() == before

    with pytest.raises(ValueError, match="key conflict"):
        requeue_runs("key", [str(failed_run())])


def test_crash_after_requeue_is_resumed(db, ollama, monkeypatch):  # noqa: F811

    target = failed_run()

    analysis = propose(ollama, 1)

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    function = TOOL_REGISTRY["requeue_runs"]["function"]

    def crash(**args):

        function(**args)

        raise SystemExit("killed")

    monkeypatch.setitem(TOOL_REGISTRY["requeue_runs"], "function", crash)

    with pytest.raises(SystemExit):
        work_once("analyst")

    monkeypatch.setitem(TOOL_REGISTRY["requeue_runs"], "function", function)

    assert get_run(target)["status"] == "QUEUED"

    # 되살린 작업이 먼저 실행되지 않게 잠시 미룬다.
    query(
        "UPDATE jobs SET available_at = NOW() + INTERVAL '1 hour' "
        "WHERE run_id = %s RETURNING id", target,
    )

    before = snapshot()

    expire_lease()

    ollama[1].append(reply(text="report"))

    work_once("analyst-2")

    assert get_run(analysis)["status"] == "COMPLETED"

    assert snapshot() == before

    assert len(query("SELECT * FROM recoveries")) == 1


# ===== 되살린 작업의 실행 =====

# C5. 원인이 그대로면 한도까지만 다시 시도하고 멈춘다.
def test_unfixed_cause_fails_again_and_stops(db, monkeypatch):

    calls = []

    def hang(service):

        calls.append(service)

        raise ToolTimeoutError("Tool timed out: search_logs")

    monkeypatch.setitem(TOOL_REGISTRY["search_logs"], "function", hang)

    run_id = failed_run()

    requeue_runs("key", [str(run_id)])

    for _ in range(6):

        work_once()

        query("UPDATE jobs SET available_at = NOW() RETURNING id")

    assert len(calls) == 3

    run = get_run(run_id)

    assert (run["status"], run["error_message"]) == (
        "FAILED", "Tool timed out: search_logs",
    )

    # 새 승인이 있으면 다시 되살릴 수 있다.
    assert list_failed_runs()["total"] == 1


# C6. 티켓을 만든 뒤 실패한 작업을 되살려도 티켓은 하나다.
@pytest.mark.parametrize("saved", [True, False], ids=["saved", "not-saved"])
def test_requeued_run_keeps_its_ticket(db, monkeypatch, saved):

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    function = TOOL_REGISTRY["create_ticket"]["function"]

    def fail_after_create(**args):

        function(**args)

        raise ToolTimeoutError("Tool timed out: create_ticket")

    decide = llm.FakeLLM.decide

    def fail_after_save(self, context):

        if context.get("ticket"):
            raise ToolTimeoutError("Tool timed out: search_logs")

        return decide(self, context)

    if saved:
        monkeypatch.setattr(llm.FakeLLM, "decide", fail_after_save)

    else:
        monkeypatch.setitem(
            TOOL_REGISTRY["create_ticket"], "function", fail_after_create
        )

    for _ in range(3):

        work_once()

        query("UPDATE jobs SET available_at = NOW() RETURNING id")

    assert get_run(run_id)["status"] == "FAILED"

    monkeypatch.setattr(llm.FakeLLM, "decide", decide)

    monkeypatch.setitem(TOOL_REGISTRY["create_ticket"], "function", function)

    requeue_runs("key", [str(run_id)])

    work_once()

    assert get_run(run_id)["status"] == "COMPLETED"

    assert len(query("SELECT * FROM tickets")) == 1


# ===== 입력 크기 =====

def test_largest_recovery_fits_the_context_window(monkeypatch):

    monkeypatch.setattr(llm, "create_client", lambda settings: None)

    model = llm.ChatLLM("ollama")

    model.scopes = [
        "logs:read", "runbook:read", "ticket:create", "jobs:read", "jobs:requeue",
    ]

    runs = [
        {"number": n, "run_id": str(uuid4()), "service": "agent-runtime",
         "error": "Tool timed out: search_logs"}
        for n in range(1, 11)
    ]

    # test_incident_log.py에서 정한 요약의 최대 크기를 쓴다.
    history = [
        {"step": 1, "tool": "search_logs", "arguments": SEARCH[1],
         "result": ["x" * 3000]},
        {"step": 2, "tool": "get_runbook", "arguments": HANG[1],
         "result": get_runbook("tool_hang")},
        {"step": 3, "tool": "list_failed_runs", "arguments": {},
         "result": {"total": 999, "runs": runs}},
        {"step": 4, "tool": "requeue_runs",
         "arguments": {"run_ids": [r["run_id"] for r in runs]},
         "result": {"requeued": 10}},
    ]

    for steps in range(5):

        context = {
            "service": "agent-runtime", "history": history[:steps],
            "manual": "manual" if steps > 1 else None,
        }

        assert model.estimate_tokens(context) <= llm.CONTEXT_WINDOW
