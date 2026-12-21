import json

from app.llm import FakeLLM, RepeatingFakeLLM
from app.registry import execute_tool


def run(service: str) -> str:

    context = {
        "service": service,
        "logs": None,
        "manual": None,
        "history": []
    }

    llm = FakeLLM()
    # llm = RepeatingFakeLLM()
    step = 0

    while True:

        step += 1

        print(f"\n===== STEP {step} =====")

        # 1. LLM에 다음 행동 요청
        action = llm.decide(context)

        print("\n[ACTION]")
        print(json.dumps(action, indent=4, ensure_ascii=False))

        # 2. 종료 여부 확인
        if action["type"] == "finish":

            context["history"].append({
                "step": step,
                "type": "finish",
                "answer": action["answer"]
            })

            print("\n===== EXECUTION HISTORY =====")
            print(json.dumps(context["history"], indent=4, ensure_ascii=False))

            return action["answer"]

        # 3. 행동 유형 검증
        if action["type"] != "tool_call":
            raise ValueError("Invalid action type")

        # 4. Tool 실행
        result = execute_tool(action)

        print("\n[TOOL RESULT]")
        print(json.dumps(result, indent=4, ensure_ascii=False))

        # 5. 실행 이력 저장
        context["history"].append({
            "step": step,
            "type": "tool_call",
            "tool": action["name"],
            "arguments": action["arguments"],
            "result": result
        })

        # 6. Context 업데이트
        if action["name"] == "search_logs":
            context["logs"] = result

        elif action["name"] == "get_runbook":
            context["manual"] = result