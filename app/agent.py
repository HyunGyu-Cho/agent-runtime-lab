import os
import json

from app.llm import FakeLLM
from app.gateway import execute_tool
from app.schemas import ToolCall, Finish
from app.control_plane import ControlPlane
from app.step_repository import save_step


def run(
    service: str,
    job: dict | None = None,
    run_data: dict | None = None,
) -> str:

    # LLM에게 전달할 Context
    context = {
        "service": service,
        "logs": None,
        "manual": None,
        "history": [],
    }

    # Runtime 실행 권한 정보
    execution_context = {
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

        "requested_service": service,
    }

    llm = FakeLLM()
    control_plane = ControlPlane()

    # Worker 실행 시 마지막으로 커밋된 체크포인트를 복원한다.
    # CLI에서 run(service)로 호출하면 빈 Context로 시작한다.
    if job is not None:
        if run_data is None or run_data["id"] != job["run_id"]:
            raise ValueError("Invalid checkpoint")

        context = run_data["context"]
        control_plane.step = run_data["current_step"]
        control_plane.used_tokens = run_data["used_tokens"]

        print(f"[RESUME] Current step: {control_plane.step}")
        print(f"[RESUME] Used tokens: {control_plane.used_tokens}")

        # finish 저장 후 complete_job 호출 전에 중단된 경우
        history = context["history"]
        if history and history[-1]["type"] == "finish":
            print("[RESUME] Using saved answer")
            return history[-1]["answer"]

    while True:

        # 1. 실행 예산 검사
        control_plane.before_llm_call(token_budget=100)

        step = control_plane.step

        # 2. LLM에게 다음 행동 요청
        raw_action = llm.decide(context)

        # 3. 토큰 및 실행 시간 검사
        control_plane.record_tokens(100)
        control_plane.check_deadline()

        print(f"\n===== STEP {step} =====")

        print(
            f"[STEP] {step}/{control_plane.max_steps}"
        )

        print(
            f"[TOKENS] {control_plane.used_tokens}/"
            f"{control_plane.max_tokens}"
        )

        # 4. LLM 응답 구조 검증
        if not isinstance(raw_action, dict):
            raise ValueError("Invalid LLM response")

        if raw_action.get("type") == "tool_call":

            action = ToolCall.model_validate(
                raw_action
            ).model_dump()

        elif raw_action.get("type") == "finish":

            action = Finish.model_validate(
                raw_action
            ).model_dump()

        else:
            raise ValueError("Invalid action type")

        print("\n[ACTION]")
        print(json.dumps(
            action,
            indent=4,
            ensure_ascii=False,
        ))

        # 5. 종료 요청 처리
        if action["type"] == "finish":

            result = action["answer"]

            context["history"].append({
                "step": step,
                "type": "finish",
                "answer": result,
            })

            # 최종 실행 단계 DB 저장
            if job is not None:

                save_step(
                    job=job,
                    step_number=step,
                    action=action,
                    result=result,
                    context=context,
                    used_tokens=control_plane.used_tokens,
                )

                print(f"[DB] STEP {step} saved")

            print("\n===== EXECUTION HISTORY =====")

            print(json.dumps(
                context["history"],
                indent=4,
                ensure_ascii=False,
            ))

            return result

        # 6. Tool 실행
        control_plane.check_deadline()

        result = execute_tool(
            action,
            execution_context,
            control_plane.deadline,
        )

        control_plane.check_deadline()

        print("\n[TOOL RESULT]")

        print(json.dumps(
            result,
            indent=4,
            ensure_ascii=False,
        ))

        # 7. 실행 이력 기록
        context["history"].append({
            "step": step,
            "type": "tool_call",
            "tool": action["name"],
            "arguments": action["arguments"],
            "result": result,
        })

        # 8. Context 업데이트
        if action["name"] == "search_logs":
            context["logs"] = result

        elif action["name"] == "get_runbook":
            context["manual"] = result

        # 9. 실행 단계 DB 저장
        if job is not None:

            save_step(
                job=job,
                step_number=step,
                action=action,
                result=result,
                context=context,
                used_tokens=control_plane.used_tokens,
            )

        print(f"[DB] STEP {step} saved")

        # 장애 발생 실험
        if os.getenv("CRASH_AFTER_STEP") == str(step):

            print(f"[CRASH] STEP {step} 이후 강제 종료", flush=True)

            os._exit(1) 
