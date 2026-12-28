import pytest

from pydantic import ValidationError

from app.runtime.schemas import (
    ToolCall,
    Finish,
    SearchLogsArgs,
    GetRunbookArgs,
    CreateTicketArgs,
)


# 1. 정상적인 Tool Call
def test_valid_tool_call():

    action = ToolCall.model_validate({
        "type": "tool_call",
        "name": "search_logs",
        "arguments": {
            "service": "payment",
        },
    })

    assert action.name == "search_logs"


# 2. 잘못된 Action 유형
def test_invalid_tool_call_type():

    with pytest.raises(ValidationError):
        ToolCall.model_validate({
            "type": "unknown",
            "name": "search_logs",
            "arguments": {},
        })


# 3. 필수 필드 누락
def test_missing_arguments():

    with pytest.raises(ValidationError):
        ToolCall.model_validate({
            "type": "tool_call",
            "name": "search_logs",
        })


# 4. 정의되지 않은 추가 필드
def test_extra_field():

    with pytest.raises(ValidationError):
        ToolCall.model_validate({
            "type": "tool_call",
            "name": "search_logs",
            "arguments": {},
            "admin": True,
        })


# 5. 정상적인 종료 응답
def test_valid_finish():

    action = Finish.model_validate({
        "type": "finish",
        "answer": "Incident resolved",
    })

    assert action.answer == "Incident resolved"


# 6. 빈 종료 응답
def test_empty_answer():

    with pytest.raises(ValidationError):
        Finish.model_validate({
            "type": "finish",
            "answer": "",
        })


# 7. 정상적인 서비스명
def test_valid_service():

    args = SearchLogsArgs.model_validate({
        "service": "payment",
    })

    assert args.service == "payment"


# 8. 잘못된 데이터 타입
def test_invalid_service_type():

    with pytest.raises(ValidationError):
        SearchLogsArgs.model_validate({
            "service": 123,
        })


# 9. 공백으로만 구성된 서비스명
def test_blank_service():

    with pytest.raises(ValidationError):
        SearchLogsArgs.model_validate({
            "service": "   ",
        })


# 10. 정상적인 Runbook 주제
def test_valid_runbook_topic():

    args = GetRunbookArgs.model_validate({
        "topic": "database_timeout",
    })

    assert args.topic == "database_timeout"


# 11. 허용되지 않은 Runbook 주제
def test_invalid_runbook_topic():

    with pytest.raises(ValidationError):
        GetRunbookArgs.model_validate({
            "topic": "unknown_error",
        })


# 12. 정상적인 티켓 생성 입력값
def test_valid_ticket():

    args = CreateTicketArgs.model_validate({
        "team": "backend",
        "title": "Database timeout",
        "priority": "HIGH",
    })

    assert args.team == "backend"
    assert args.priority == "HIGH"


# 13. 허용되지 않은 담당 팀
def test_invalid_ticket_team():

    with pytest.raises(ValidationError):
        CreateTicketArgs.model_validate({
            "team": "unknown",
            "title": "Database timeout",
            "priority": "HIGH",
        })


# 14. 허용되지 않은 우선순위
def test_invalid_ticket_priority():

    with pytest.raises(ValidationError):
        CreateTicketArgs.model_validate({
            "team": "backend",
            "title": "Database timeout",
            "priority": "CRITICAL",
        })


# 15. 티켓 제목 길이 초과
def test_ticket_title_too_long():

    with pytest.raises(ValidationError):
        CreateTicketArgs.model_validate({
            "team": "backend",
            "title": "A" * 201,
            "priority": "HIGH",
        })