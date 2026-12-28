import time

import pytest

from unittest.mock import Mock
from pydantic import ValidationError

from app.runtime.gateway import execute_tool
from app.runtime.registry import TOOL_REGISTRY


@pytest.fixture
def execution_context():
    return {
        "user_id": "user-001",
        "agent_id": "incident-agent",

        "user_scopes": [
            "logs:read",
            "runbook:read",
            "ticket:create",
        ],

        "agent_scopes": [
            "logs:read",
            "runbook:read",
        ],

        "allowed_services": [
            "payment",
            "order",
        ],

        "requested_service": "payment",
    }


@pytest.fixture
def search_action():
    return {
        "type": "tool_call",
        "name": "search_logs",
        "arguments": {
            "service": "payment",
        },
    }


@pytest.fixture
def ticket_action():
    return {
        "type": "tool_call",
        "name": "create_ticket",
        "arguments": {
            "team": "backend",
            "title": "Database timeout",
            "priority": "HIGH",
        },
    }


@pytest.fixture
def deadline():
    return time.monotonic() + 30


# 1. 정상적인 Tool 실행
def test_normal_tool_call(
    execution_context,
    search_action,
    deadline,
):
    result = execute_tool(
        search_action,
        execution_context,
        deadline,
    )

    assert "ERROR: Database connection timeout" in result


# 2. 등록되지 않은 Tool 차단
def test_unknown_tool(
    execution_context,
    search_action,
    deadline,
):
    search_action["name"] = "delete_database"

    with pytest.raises(ValueError, match="Unknown tool"):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 3. 잘못된 입력값 차단
def test_invalid_arguments(
    execution_context,
    search_action,
    deadline,
):
    search_action["arguments"]["service"] = 123

    with pytest.raises(ValidationError):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 4. 사용자 권한 부족
def test_user_scope_denied(
    execution_context,
    search_action,
    deadline,
):
    execution_context["user_scopes"] = []

    with pytest.raises(PermissionError, match="User scope denied"):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 5. Agent 권한 부족
def test_agent_scope_denied(
    execution_context,
    ticket_action,
    deadline,
    monkeypatch,
):
    mock_tool = Mock()

    monkeypatch.setitem(
        TOOL_REGISTRY["create_ticket"],
        "function",
        mock_tool,
    )

    with pytest.raises(PermissionError, match="Agent scope denied"):
        execute_tool(
            ticket_action,
            execution_context,
            deadline,
        )

    mock_tool.assert_not_called()


# 6. 허용되지 않은 리소스 접근
def test_resource_access_denied(
    execution_context,
    search_action,
    deadline,
):
    search_action["arguments"]["service"] = "admin"

    with pytest.raises(
        PermissionError,
        match="Resource access denied",
    ):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 7. 사용자 요청 범위 이탈
def test_task_scope_violation(
    execution_context,
    search_action,
    deadline,
):
    search_action["arguments"]["service"] = "order"

    with pytest.raises(
        PermissionError,
        match="Task scope violation",
    ):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 8. 사용자 승인 거절
def test_approval_rejected(
    execution_context,
    ticket_action,
    deadline,
    monkeypatch,
):
    execution_context["agent_scopes"].append("ticket:create")

    mock_tool = Mock()

    monkeypatch.setitem(
        TOOL_REGISTRY["create_ticket"],
        "function",
        mock_tool,
    )

    monkeypatch.setattr(
        "app.runtime.gateway.request_approval",
        lambda name, args: False,
    )

    with pytest.raises(
        PermissionError,
        match="User rejected execution",
    ):
        execute_tool(
            ticket_action,
            execution_context,
            deadline,
        )

    mock_tool.assert_not_called()


# 9. 사용자 승인 성공
def test_approval_accepted(
    execution_context,
    ticket_action,
    deadline,
    monkeypatch,
):
    execution_context["agent_scopes"].append("ticket:create")

    mock_approval = Mock(return_value=True)

    mock_tool = Mock(return_value={
        "ticket_id": "TICKET-001",
        "status": "CREATED",
    })

    monkeypatch.setattr(
        "app.runtime.gateway.request_approval",
        mock_approval,
    )

    monkeypatch.setitem(
        TOOL_REGISTRY["create_ticket"],
        "function",
        mock_tool,
    )

    result = execute_tool(
        ticket_action,
        execution_context,
        deadline,
    )

    mock_approval.assert_called_once()
    mock_tool.assert_called_once_with(
        **ticket_action["arguments"]
    )

    assert result["status"] == "CREATED"


# 10. 전체 실행 제한시간 초과
def test_deadline_exceeded(
    execution_context,
    search_action,
):
    expired_deadline = time.monotonic() - 1

    with pytest.raises(TimeoutError, match="Deadline exceeded"):
        execute_tool(
            search_action,
            execution_context,
            expired_deadline,
        )


# 11. Tool 실행 제한시간 초과
def test_tool_timeout(
    execution_context,
    search_action,
    deadline,
    monkeypatch,
):
    def slow_tool(service):
        time.sleep(0.3)
        return []

    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"],
        "function",
        slow_tool,
    )

    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"],
        "timeout_seconds",
        0.05,
    )

    with pytest.raises(TimeoutError):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )


# 12. Tool 결과 크기 초과
def test_result_size_exceeded(
    execution_context,
    search_action,
    deadline,
    monkeypatch,
):
    monkeypatch.setitem(
        TOOL_REGISTRY["search_logs"],
        "max_result_bytes",
        10,
    )

    with pytest.raises(
        ValueError,
        match="Tool result size exceeded",
    ):
        execute_tool(
            search_action,
            execution_context,
            deadline,
        )