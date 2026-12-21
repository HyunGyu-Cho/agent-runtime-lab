from app.tools import search_logs, get_runbook


TOOL_REGISTRY = {
    "search_logs": {
        "function": search_logs,
        "description": "서비스의 장애 로그를 조회한다.",
        "tool_type": "READ",
        "required_scope": "logs:read",
        "requires_approval": False,
        "timeout_seconds": 5,
        "max_result_bytes": 100000
    },

    "get_runbook": {
        "function": get_runbook,
        "description": "장애 유형에 해당하는 대응 매뉴얼을 조회한다.",
        "tool_type": "READ",
        "required_scope": "runbook:read",
        "requires_approval": False,
        "timeout_seconds": 3,
        "max_result_bytes": 50000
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

    # 현재 단계에서는 승인 없는 읽기 도구만 실행
    if tool["tool_type"] != "READ" or tool["requires_approval"]:
        raise PermissionError("Tool execution is not allowed")

    function = tool["function"]

    return function(**arguments)