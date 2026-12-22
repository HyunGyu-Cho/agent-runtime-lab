from app.registry import get_tool
from app.approval import request_approval


def execute_tool(action: dict, execution_context: dict):

    name = action["name"]
    arguments = action["arguments"]

    tool = get_tool(name)

    # 1. 입력 검증
    schema = tool["input_schema"]
    validated_args = schema.model_validate(arguments)

    args = validated_args.model_dump()

    # 2. 사용자 권한 검증
    required_scope = tool["required_scope"]

    if required_scope not in execution_context["user_scopes"]:
        raise PermissionError("User scope denied")

    # 3. Agent 권한 검증
    if required_scope not in execution_context["agent_scopes"]:
        raise PermissionError("Agent scope denied")

    # 4. 작업 유형 검증
    if tool["tool_type"] not in ("READ", "WRITE"):
        raise PermissionError("Unknown tool type")

    # 5. 사용자 승인
    if tool["tool_type"] == "WRITE" or tool["requires_approval"]:

        approved = request_approval(name, args)

        if not approved:
            raise PermissionError("User rejected execution")

    # 6. 승인된 인자로 실행
    function = tool["function"]

    return function(**args)