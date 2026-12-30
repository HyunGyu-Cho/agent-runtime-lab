import json

import httpx2
import pytest

from openai import OpenAI

from app import worker
from app.runtime import llm
from app.runtime.agent import run
from app.runtime.registry import TOOL_REGISTRY
from app.storage.approval_repository import approve_approval
from app.storage.run_repository import create_run, get_run

from conftest import query, work_once


# 실제 SDK에 네트워크 대신 정해 둔 Ollama 응답을 연결한다.

LOGS = ("search_logs", {"service": "payment"})

RUNBOOK = ("get_runbook", {"topic": "database_timeout"})

TICKET = (
    "create_ticket", {"title": "DB timeout", "team": "infra", "priority": "HIGH"}
)

TOKENS = 120


def reply(*calls, text="", finish=None, refusal=None):

    message = {"role": "assistant", "content": text}

    if refusal:
        message["refusal"] = refusal

    if calls:

        message["tool_calls"] = [
            {
                "id": f"call-{n}",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": (
                        args if isinstance(args, str) else json.dumps(args)
                    ),
                },
            }
            for n, (name, args) in enumerate(calls)
        ]

    return httpx2.Response(200, json={
        "id": "chat-1", "object": "chat.completion", "created": 1,
        "model": "qwen2.5:7b",
        "choices": [{
            "index": 0, "message": message,
            "finish_reason": finish or ("tool_calls" if calls else "stop"),
        }],
        "usage": {
            "prompt_tokens": 100, "completion_tokens": 20,
            "total_tokens": TOKENS,
        },
    })


def error(status, code=None):

    return httpx2.Response(
        status, json={"error": {"message": "secret-key", "code": code}}
    )


@pytest.fixture
def ollama(monkeypatch):

    requests, replies = [], []

    def handler(request):

        requests.append(json.loads(request.content))

        answer = replies.pop(0)

        if isinstance(answer, Exception):
            raise answer

        return answer

    monkeypatch.setenv("LLM_PROVIDER", "ollama")

    monkeypatch.setattr(llm, "_spent_usd", 0.0)

    monkeypatch.setattr(llm, "create_client", lambda settings: OpenAI(
        base_url="http://test/v1", api_key="test", max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    ))

    return requests, replies


@pytest.fixture
def tool_calls(monkeypatch):

    calls = []

    for tool in TOOL_REGISTRY.values():

        def record(function=tool["function"], **args):

            calls.append(function.__name__)

            return function(**args)

        monkeypatch.setitem(tool, "function", record)

    return calls


# ===== 정상 실행 =====

def test_run_rebuilds_conversation_from_history(ollama):

    requests, replies = ollama

    replies += [reply(LOGS), reply(RUNBOOK), reply(text="report")]

    assert run("payment") == "report"

    assert [m["role"] for m in requests[2]["messages"]] == [
        "system", "user", "assistant", "tool", "assistant", "tool",
    ]

    assert "Database connection timeout" in requests[2]["messages"][3]["content"]

    # 권한이 없는 도구는 제공하지 않는다.
    assert [t["function"]["name"] for t in requests[0]["tools"]] == [
        "search_logs", "get_runbook",
    ]


# ===== C5. 재시도할 오류와 바로 끝낼 오류 =====

@pytest.mark.parametrize("failure", [
    error(429), error(500), error(503), error(529),
    httpx2.ConnectError("refused"), httpx2.ReadTimeout("slow"),
], ids=["429", "500", "503", "529", "refused", "timeout"])
def test_transient_error_is_retried(db, monkeypatch, ollama, failure):

    monkeypatch.setenv("APPROVAL_LAB", "0")

    requests, replies = ollama

    replies += [reply(LOGS), failure, reply(RUNBOOK), reply(text="report")]

    run_id = create_run("payment")["id"]

    work_once("worker-a")

    assert get_run(run_id)["status"] == "QUEUED"

    # 저장된 1단계는 다시 하지 않는다.
    assert get_run(run_id)["current_step"] == 1

    query("UPDATE jobs SET available_at = NOW() RETURNING id")

    work_once("worker-b")

    assert get_run(run_id)["status"] == "COMPLETED"

    assert len(requests) == 4


@pytest.mark.parametrize("failure", [
    error(400), error(401), error(404), error(429, "insufficient_quota"),
], ids=["400", "401", "404", "quota"])
def test_permanent_error_fails_at_once(db, ollama, failure):

    requests, replies = ollama

    replies.append(failure)

    run_id = create_run("payment")["id"]

    work_once()

    saved = get_run(run_id)

    assert saved["status"] == "FAILED"

    assert "secret-key" not in saved["error_message"]

    assert len(requests) == 1


# ===== C6. 잘못된 응답이면 도구를 실행하지 않는다 =====

@pytest.mark.parametrize("answer", [
    reply(("delete_logs", {})),
    reply(TICKET),
    reply(("search_logs", {"service": 1})),
    reply(("search_logs", {"service": "payment", "extra": 1})),
    reply(("search_logs", {"service": "order"})),
    reply(("search_logs", '{"service": "pay')),
    reply(("search_logs", "[]")),
    reply(LOGS, RUNBOOK),
    reply(LOGS, finish="length"),
    reply(LOGS, finish="content_filter"),
    reply(LOGS, refusal="no"),
    reply(text="half a rep", finish="length"),
    reply(text=" "),
    reply(text='<tool_call>{"name": "search_logs"}</tool_call>'),
], ids=[
    "unknown", "no-scope", "type", "extra", "other-service", "broken-json",
    "not-object", "two-calls", "cut-call", "filtered", "refusal",
    "cut-text", "empty", "call-in-text",
])
def test_bad_response_runs_no_tool(ollama, tool_calls, answer):

    requests, replies = ollama

    replies.append(answer)

    with pytest.raises((ValueError, PermissionError)):
        run("payment")

    assert tool_calls == []

    assert len(requests) == 1


# ===== C7. 한도에 닿으면 다음 호출을 하지 않는다 =====

def test_token_limit_stops_next_call(ollama, monkeypatch):

    requests, replies = ollama

    replies.append(reply(LOGS))

    original = llm.ChatLLM.estimate_tokens

    # 첫 호출은 한도 안, 두 번째 호출은 첫 사용량을 더하면 한도 초과
    monkeypatch.setattr(llm.ChatLLM, "max_tokens", 3000)

    monkeypatch.setattr(
        llm.ChatLLM, "estimate_tokens",
        lambda self, context: 2950 if original(self, context) else 0,
    )

    with pytest.raises(RuntimeError, match="Token budget exceeded"):
        run("payment")

    assert len(requests) == 1


def test_deadline_stops_next_call(ollama, monkeypatch):

    requests, replies = ollama

    replies.append(reply(LOGS))

    now = [0.0]

    monkeypatch.setattr("time.monotonic", lambda: now[0])

    def slow(context, *args, **kwargs):

        now[0] += llm.ChatLLM.timeout_seconds

        return ["ERROR"]

    monkeypatch.setattr("app.runtime.agent.execute_tool", slow)

    with pytest.raises(TimeoutError, match="Deadline exceeded"):
        run("payment")

    assert len(requests) == 1


# 공통 비용 계산을 검사하려고 Ollama에 가격을 붙인다.
def test_cost_limit_stops_next_call(ollama, monkeypatch):

    requests, replies = ollama

    replies.append(reply(LOGS))

    original = llm.provider_settings

    monkeypatch.setattr(llm, "provider_settings", lambda provider: {
        **original(provider), "input_price": 0.0, "output_price": 1000.0,
    })

    # 호출당 최대 1달러, 실제 0.02달러
    monkeypatch.setenv("LLM_COST_LIMIT_USD", "1.01")

    with pytest.raises(llm.LLMRequestError, match="cost budget"):
        run("payment")

    assert len(requests) == 1

    assert llm._spent_usd == pytest.approx(0.02)


def test_large_context_is_not_sent(ollama, monkeypatch):

    requests, replies = ollama

    replies.append(reply(LOGS))

    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"], "function",
        lambda service: ["x" * llm.CONTEXT_WINDOW],
    )

    with pytest.raises(llm.LLMRequestError, match="context window"):
        run("payment")

    assert len(requests) == 1


# ===== C8. 승인과 토큰 =====

def test_ticket_is_not_offered_twice(db, ollama):

    requests, replies = ollama

    replies += [reply(LOGS), reply(RUNBOOK), reply(TICKET), reply(TICKET)]

    run_id = create_run("payment")["id"]

    work_once("worker-a")

    assert get_run(run_id)["used_tokens"] == TOKENS * 3

    assert query("SELECT * FROM tickets") == []

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    work_once("worker-b")

    # 네 번째 응답이 티켓을 또 제안했지만 거부했다.
    assert "not offered" in get_run(run_id)["error_message"]

    assert "create_ticket" not in [
        t["function"]["name"] for t in requests[3]["tools"]
    ]

    assert len(query("SELECT * FROM approvals")) == 1

    assert len(query("SELECT * FROM tickets")) == 1


# 실험에서 Qwen이 티켓을 만들지 않고 만들었다고 보고한 경우
def test_report_without_ticket_is_rejected(db, ollama):

    requests, replies = ollama

    replies += [
        reply(LOGS), reply(RUNBOOK), reply(text="A ticket has been created."),
    ]

    run_id = create_run("payment")["id"]

    work_once()

    saved = get_run(run_id)

    assert (saved["status"], saved["result"]) == ("FAILED", None)

    assert "ticket not created" in saved["error_message"]

    assert "create_ticket" in requests[2]["messages"][-1]["content"]


def test_tokens_add_up_after_approval(db, ollama):

    requests, replies = ollama

    replies += [
        reply(LOGS), reply(RUNBOOK), reply(TICKET), reply(text="report"),
    ]

    run_id = create_run("payment")["id"]

    work_once("worker-a")

    [approval] = query("SELECT * FROM approvals")

    approve_approval(approval["id"], "tester")

    work_once("worker-b")

    saved = get_run(run_id)

    assert (saved["status"], saved["used_tokens"]) == ("COMPLETED", TOKENS * 4)

    assert len(requests) == 4


# ===== 설정과 기록 =====

def test_unknown_provider_stops_worker(monkeypatch):

    monkeypatch.setenv("LLM_PROVIDER", "olama")

    monkeypatch.setattr(
        worker, "open_pool", lambda size: pytest.fail("worker started")
    )

    with pytest.raises(ValueError, match="Unknown LLM_PROVIDER"):
        worker.main()


def test_call_is_logged_even_if_rejected(ollama, capsys):

    ollama[1].append(reply(text=" "))

    with pytest.raises(ValueError):
        run("payment")

    [event] = [
        json.loads(line) for line in capsys.readouterr().err.splitlines()
    ]

    assert (event["event"], event["step"], event["outcome"]) == (
        "llm_call", 1, "invalid"
    )

    assert (event["input_tokens"], event["output_tokens"]) == (100, 20)
