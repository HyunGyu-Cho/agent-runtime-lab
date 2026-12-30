import json
import os
import subprocess
import sys

from uuid import uuid4

import pytest

pytest.importorskip("langgraph")
pytest.importorskip("langgraph.checkpoint.postgres")

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row

from app.runtime.agent import run
from app.runtime.llm import FakeLLM
from app.runtime.registry import TOOL_REGISTRY
from app.storage.approval_repository import approve_approval
from app.storage.database import get_connection
from app.storage.run_repository import get_run
from experiments import langgraph_agent as agent

from conftest import ROOT, query, request_ticket_approval, work_once
from test_chat_llm import LOGS, RUNBOOK, TICKET, ollama, reply  # noqa: F401


@pytest.fixture
def graph():

    return agent.build_graph(InMemorySaver())


@pytest.fixture
def pg_graph(db):

    with get_connection() as conn:

        conn.autocommit = True

        conn.row_factory = dict_row

        saver = PostgresSaver(conn)

        saver.setup()

        yield agent.build_graph(saver)


def thread():

    return str(uuid4())


# 인자와 도구 결과는 문자열 안의 JSON이라 풀어서 비교한다.
def parsed(requests):

    requests = json.loads(json.dumps(requests))

    for request in requests:

        for message in request["messages"]:

            for call in message.get("tool_calls", []):

                call["function"]["arguments"] = json.loads(
                    call["function"]["arguments"]
                )

            if message["role"] == "tool":
                message["content"] = json.loads(message["content"])

    return requests


# ===== C1. 같은 이력이면 같은 요청 =====

@pytest.mark.parametrize("service, topic", [
    ("payment", "database_timeout"),
    ("order", "external_api_timeout"),
    ("agent-runtime", "no_incident"),
])
def test_requests_are_identical(ollama, graph, service, topic):  # noqa: F811

    requests, replies = ollama

    answers = [
        ("search_logs", {"service": service}), ("get_runbook", {"topic": topic}),
    ]

    replies += [*map(reply, answers), reply(text="report")]

    assert run(service) == "report"

    ours = requests.copy()

    requests.clear()

    replies += [*map(reply, answers), reply(text="report")]

    state = agent.start(graph, thread(), service)

    assert state["action"]["answer"] == "report"

    assert len(ours) == 3

    # 문자열까지 같다.
    assert json.dumps(requests) == json.dumps(ours)


def test_requests_match_across_approval(pg_graph, ollama):  # noqa: F811

    requests, replies = ollama

    script = [reply(LOGS), reply(RUNBOOK), reply(TICKET), reply(text="report")]

    replies += script

    run_id, approval = request_ticket_approval()

    approve_approval(approval["id"], "tester")

    assert work_once("worker-b") is not None

    assert get_run(run_id)["result"] == "report"

    ours = requests.copy()

    requests.clear()

    replies += script

    thread_id = thread()

    agent.start(pg_graph, thread_id, "payment", propose_ticket=True)

    agent.answer(pg_graph, thread_id, "APPROVED")

    assert len(ours) == len(requests) == 4

    # 티켓 번호는 실행마다 다르다.
    ours, theirs = parsed(ours), parsed(requests)

    for request in (ours[3], theirs[3]):
        assert request["messages"][-1]["content"].pop("ticket_id")

    assert theirs == ours


# ===== 승인과 중복 방지 =====

def test_ticket_is_created_only_after_approval(pg_graph):

    thread_id = thread()

    state = agent.start(pg_graph, thread_id, "payment", propose_ticket=True)

    [pending] = state["__interrupt__"]

    assert pending.value["tool"] == "create_ticket"

    assert query("SELECT * FROM tickets") == []

    state = agent.answer(pg_graph, thread_id, "APPROVED")

    assert state["action"]["type"] == "finish"

    [ticket] = query("SELECT * FROM tickets")

    assert ticket["idempotency_key"] == f"{thread_id}:3:create_ticket"


def test_rejected_ticket_is_not_created(pg_graph):

    thread_id = thread()

    agent.start(pg_graph, thread_id, "payment", propose_ticket=True)

    agent.answer(pg_graph, thread_id, "REJECTED")

    assert pg_graph.get_state({"configurable": {"thread_id": thread_id}}).next == ()

    assert query("SELECT * FROM tickets") == []


# 티켓을 만든 뒤 저장하지 못하고 끊긴 경우
def test_retry_reuses_the_ticket(pg_graph, monkeypatch):

    thread_id = thread()

    create = TOOL_REGISTRY["create_ticket"]["function"]

    def crash(**args):

        create(**args)

        raise ConnectionError("lost")

    agent.start(pg_graph, thread_id, "payment", propose_ticket=True)

    monkeypatch.setitem(TOOL_REGISTRY["create_ticket"], "function", crash)

    with pytest.raises(ConnectionError):
        agent.answer(pg_graph, thread_id, "APPROVED")

    monkeypatch.setitem(TOOL_REGISTRY["create_ticket"], "function", create)

    state = agent.resume(pg_graph, thread_id)

    [ticket] = query("SELECT * FROM tickets")

    assert state["ticket"]["ticket_id"] == str(ticket["id"])


# ===== 재개와 한도 =====

def test_resume_does_not_repeat_saved_steps(graph, monkeypatch):

    calls = []

    decide = FakeLLM.decide

    def crash_once(self, context):

        calls.append(len(context["history"]) + 1)

        if calls == [1, 2, 3]:
            raise ConnectionError("lost")

        return decide(self, context)

    monkeypatch.setattr(FakeLLM, "decide", crash_once)

    thread_id = thread()

    with pytest.raises(ConnectionError):
        agent.start(graph, thread_id, "payment")

    state = agent.resume(graph, thread_id)

    assert calls == [1, 2, 3, 3]

    assert (state["step"], state["used_tokens"]) == (3, 300)


def test_limits_continue_after_resume(graph, monkeypatch):

    # 끝내지 않고 로그만 계속 조회한다.
    monkeypatch.setattr(FakeLLM, "decide", lambda self, context: {
        "type": "tool_call", "name": "search_logs",
        "arguments": {"service": context["service"]},
    })

    thread_id = thread()

    for execute in (
        lambda: agent.start(graph, thread_id, "payment"),
        lambda: agent.resume(graph, thread_id),
    ):

        with pytest.raises(RuntimeError, match="Step budget exceeded"):
            execute()

    state = graph.get_state({"configurable": {"thread_id": thread_id}}).values

    assert len(state["history"]) == 5


# ===== 외부 전송 차단 =====

def test_tracing_stays_off_even_if_enabled_by_env():

    code = (
        "import experiments.langgraph_agent\n"
        "from langsmith.utils import tracing_is_enabled\n"
        "from langchain_core.tracers.context import _tracing_v2_is_enabled\n"
        "print(tracing_is_enabled(), _tracing_v2_is_enabled())"
    )

    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, text=True, capture_output=True,
        check=True, env={
            **os.environ, "LANGSMITH_TRACING": "true", "LANGCHAIN_TRACING_V2": "true",
        },
    )

    assert result.stdout.split() == ["False", "False"]
