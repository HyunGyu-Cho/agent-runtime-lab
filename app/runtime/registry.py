from app.runtime.tools import search_logs, get_runbook, create_ticket
from app.runtime.schemas import SearchLogsArgs, GetRunbookArgs, CreateTicketArgs

TOOL_REGISTRY = {
    "search_logs": {
        "function": search_logs,
        "input_schema": SearchLogsArgs,
        "description": "서비스의 장애 로그를 조회한다.",
        "tool_type": "READ",
        "required_scope": "logs:read",
        "requires_approval": False,
        # 별도 프로세스에서 실행하고, 시간이 지나면 강제로 끝낸다.
        # 도중에 끝내도 되는 조회 도구에만 사용한다.
        "isolated": True,
        "timeout_seconds": 5,
        "max_result_bytes": 100000
    },

    "get_runbook": {
        "function": get_runbook,
        "input_schema": GetRunbookArgs,
        "description": "장애 유형에 해당하는 대응 매뉴얼을 조회한다.",
        "tool_type": "READ",
        "required_scope": "runbook:read",
        "requires_approval": False,
        "isolated": True,
        "timeout_seconds": 3,
        "max_result_bytes": 50000
    },

    "create_ticket": {
    "function": create_ticket,
    "input_schema": CreateTicketArgs,
    "description": "담당 팀에 장애 티켓을 생성한다.",
    "tool_type": "WRITE",
    "required_scope": "ticket:create",
    "requires_approval": True,
    # 프로세스를 나누면 DB 연결이 Worker마다 하나 더 필요하다.
    # 대신 쿼리 시간을 제한한다. (ticket_repository.py)
    "isolated": False,
    "timeout_seconds": 10,
    "max_result_bytes": 10000
    }
}


def get_tool(name: str) -> dict:

    tool = TOOL_REGISTRY.get(name)

    if tool is None:
        raise ValueError(f"Unknown tool: {name}")

    return tool


def execute_tool(action: dict):

    name = action["name"]
    arguments = action["arguments"]

    tool = get_tool(name)

    # Tool 입력 스키마 조회
    schema = tool["input_schema"]

    # 입력값 검증
    validated_args = schema.model_validate(arguments)

    # 실행 정책 검증
    if tool["tool_type"] != "READ" or tool["requires_approval"]:
        raise PermissionError("Tool execution is not allowed")

    # 실제 함수 실행
    function = tool["function"]

    return function(**validated_args.model_dump())