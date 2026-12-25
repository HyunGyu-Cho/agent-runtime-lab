import json
import time

from concurrent.futures import ThreadPoolExecutor

from app.registry import get_tool
from app.approval import request_approval


executor = ThreadPoolExecutor(max_workers=4)


# 승인 요청이 필요한 경우 사용하는 예외
class ApprovalRequired(Exception):

    def __init__(self, name: str, arguments: dict):

        super().__init__(name)

        self.action = {
            "type": "tool_call",
            "name": name,
            "arguments": arguments,
        }


def execute_tool(
    action: dict,
    execution_context: dict,
    deadline: float,
):

    name = action["name"]
    arguments = action["arguments"]

    # 1. 등록된 Tool인지 확인
    tool = get_tool(name)

    # 2. 입력값 Schema 검증
    schema = tool["input_schema"]

    args = schema.model_validate(arguments).model_dump()

    # 3. 사용자 권한 검사
    required_scope = tool["required_scope"]

    if required_scope not in execution_context["user_scopes"]:

        raise PermissionError("User scope denied")

    # 4. Agent 권한 검사
    if required_scope not in execution_context["agent_scopes"]:

        raise PermissionError("Agent scope denied")

    # 5. 리소스 접근 범위 검사
    if name == "search_logs":

        service = args["service"]

        if service not in execution_context["allowed_services"]:

            raise PermissionError("Resource access denied")

        # 6. 사용자 요청 범위 검사
        if service != execution_context["requested_service"]:

            raise PermissionError("Task scope violation")

    # 7. Tool 유형 검사
    if tool["tool_type"] not in ("READ", "WRITE"):

        raise PermissionError("Unknown tool type")

    # 8. 사용자 승인 검사
    if tool["tool_type"] == "WRITE" or tool["requires_approval"]:

        # Worker 환경에서는 DB 승인 대기로 전환
        if execution_context.get("worker_mode"):

            if time.monotonic() >= deadline:

                raise TimeoutError("Deadline exceeded")

            raise ApprovalRequired(name, args)

        # 기존 CLI 환경에서는 직접 승인
        approved = request_approval(name, args)

        if not approved:

            raise PermissionError("User rejected execution")

    # 9. 전체 실행 제한시간 확인
    remaining_time = deadline - time.monotonic()

    if remaining_time <= 0:

        raise TimeoutError("Deadline exceeded")

    # 10. Tool 실행 제한시간 결정
    timeout = min(
        tool["timeout_seconds"],
        remaining_time,
    )

    # 11. 작업 스레드에 Tool 실행 요청
    future = executor.submit(
        tool["function"],
        **args,
    )

    # 12. Tool 실행 결과 대기
    try:

        result = future.result(timeout=timeout)

    except TimeoutError:

        future.cancel()

        raise

    # 13. 결과 데이터 크기 검사
    result_json = json.dumps(
        result,
        ensure_ascii=False,
    )

    result_bytes = len(result_json.encode("utf-8"))

    if result_bytes > tool["max_result_bytes"]:

        raise ValueError("Tool result size exceeded")

    # 14. Runtime에 결과 반환
    return result