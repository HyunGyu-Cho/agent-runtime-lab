import json
import time

from concurrent.futures import ThreadPoolExecutor

from app.runtime.registry import get_tool
from app.runtime.approval import request_approval
from app.runtime.tool_process import ToolTimeoutError, tool_process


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


# 저장된 승인이 실행하려는 행동과 일치하는지 검사
def validate_approval(approval: dict, name: str, args: dict) -> None:

    if approval["status"] != "APPROVED":

        raise PermissionError("Tool approval not granted")

    if (
        approval["tool_name"] != name
        or approval["arguments"] != args
    ):

        raise PermissionError("Tool approval mismatch")


def execute_tool(
    action: dict,
    execution_context: dict,
    deadline: float,
    approval: dict | None = None,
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

            if approval is None:

                raise ApprovalRequired(name, args)

            validate_approval(approval, name, args)

            # 재시도해도 같은 키를 전달해 중복 실행 방지
            args = {
                **args,
                "idempotency_key": approval["idempotency_key"],
            }

        # 기존 CLI 환경에서는 직접 승인
        else:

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

    # 11. 별도 프로세스에서 Tool 실행
    if tool["isolated"]:

        try:

            result = tool_process.call(tool["function"], args, timeout)

        except ToolTimeoutError:

            # Tool이 아니라 전체 실행 시간이 부족했던 경우
            if timeout < tool["timeout_seconds"]:

                raise TimeoutError("Deadline exceeded") from None

            raise

    # 12. 작업 스레드에서 Tool 실행
    else:

        future = executor.submit(
            tool["function"],
            **args,
        )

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