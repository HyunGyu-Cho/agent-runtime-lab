import json

from app.llm import FakeLLM
from app.gateway import execute_tool
from app.schemas import ToolCall, Finish


def run(service: str) -> str:

    # 1. LLM 판단을 위한 Context
    context = {
        "service": service,
        "logs": None,
        "manual": None,
        "history": []
    }

    # 2. 백엔드 실행 권한 관리
    execution_context = {
        "user_id": "user-001",
        "agent_id": "incident-agent",
        "user_scopes": [
            "logs:read",
            "runbook:read",
            "ticket:create"
        ],
        "agent_scopes": [
            "logs:read",
            "runbook:read"
        ]
    }

    llm = FakeLLM()
    step = 0

    # 3. Agent Loop
    while True:

        step += 1

        print(f"\n===== STEP {step} =====")

        # 4. LLM에 다음 행동 요청
        raw_action = llm.decide(context)

        # 5. LLM 응답 구조 검증
        if not isinstance(raw_action, dict):
            raise ValueError("Invalid LLM response")

        if raw_action.get("type") == "tool_call":
            action = ToolCall.model_validate(raw_action).model_dump()

        elif raw_action.get("type") == "finish":
            action = Finish.model_validate(raw_action).model_dump()

        else:
            raise ValueError("Invalid action type")

        print("\n[ACTION]")
        print(json.dumps(action, indent=4, ensure_ascii=False))

        # 6. 종료 여부 확인
        if action["type"] == "finish":

            context["history"].append({
                "step": step,
                "type": "finish",
                "answer": action["answer"]
            })

            print("\n===== EXECUTION HISTORY =====")
            print(json.dumps(
                context["history"],
                indent=4,
                ensure_ascii=False
            ))

            return action["answer"]

        # 7. Tool Gateway를 통한 검증 및 실행
        result = execute_tool(action, execution_context)

        print("\n[TOOL RESULT]")
        print(json.dumps(result, indent=4, ensure_ascii=False))

        # 8. 실행 이력 저장
        context["history"].append({
            "step": step,
            "type": "tool_call",
            "tool": action["name"],
            "arguments": action["arguments"],
            "result": result
        })

        # 9. Context 업데이트
        if action["name"] == "search_logs":
            context["logs"] = result

        elif action["name"] == "get_runbook":
            context["manual"] = result