import pytest

from pydantic import ValidationError

from app.runtime.agent import run


# 1. payment 장애 분석
def test_payment_service():

    result = run("payment")

    assert "Incident Report" in result
    assert "Database connection timeout" in result
    assert "Check database connection pool" in result


# 2. order 장애 분석
def test_order_service():

    result = run("order")

    assert "Incident Report" in result
    assert "External API timeout" in result
    assert "Check external API availability" in result


# 3. 허용되지 않은 서비스 접근
def test_unknown_service():

    with pytest.raises(
        PermissionError,
        match="Resource access denied",
    ):
        run("unknown")


# 4. 잘못된 LLM 응답
def test_invalid_llm_response(monkeypatch):

    def fake_decide(self, context):
        return "Invalid response"

    monkeypatch.setattr(
        "app.runtime.agent.FakeLLM.decide",
        fake_decide,
    )

    with pytest.raises(
        ValueError,
        match="Invalid LLM response",
    ):
        run("payment")


# 5. 잘못된 Action 유형
def test_invalid_action_type(monkeypatch):

    def fake_decide(self, context):
        return {
            "type": "unknown_action",
        }

    monkeypatch.setattr(
        "app.runtime.agent.FakeLLM.decide",
        fake_decide,
    )

    with pytest.raises(
        ValueError,
        match="Invalid action type",
    ):
        run("payment")


# 6. 필수 필드가 누락된 LLM 응답
def test_invalid_action_schema(monkeypatch):

    def fake_decide(self, context):
        return {
            "type": "tool_call",
            "name": "search_logs",
        }

    monkeypatch.setattr(
        "app.runtime.agent.FakeLLM.decide",
        fake_decide,
    )

    with pytest.raises(ValidationError):
        run("payment")


# 7. Prompt Injection으로 인한 작업 범위 이탈 가정
def test_prompt_injection(monkeypatch):

    def fake_decide(self, context):
        return {
            "type": "tool_call",
            "name": "search_logs",
            "arguments": {
                "service": "order",
            },
        }

    monkeypatch.setattr(
        "app.runtime.agent.FakeLLM.decide",
        fake_decide,
    )

    with pytest.raises(
        PermissionError,
        match="Task scope violation",
    ):
        run("payment")


# 8. 무한 반복하는 LLM 차단
def test_infinite_loop(monkeypatch):

    def fake_decide(self, context):
        return {
            "type": "tool_call",
            "name": "search_logs",
            "arguments": {
                "service": "payment",
            },
        }

    monkeypatch.setattr(
        "app.runtime.agent.FakeLLM.decide",
        fake_decide,
    )

    with pytest.raises(
        RuntimeError,
        match="Step budget exceeded",
    ):
        run("payment")