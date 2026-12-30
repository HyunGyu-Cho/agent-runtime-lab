import os
import json

from app.runtime.llm import FakeLLM, create_chat_llm
from app.runtime.gateway import execute_tool, ApprovalRequired
from app.runtime.schemas import ToolCall, Finish
from app.runtime.control_plane import ControlPlane
from app.storage.job_repository import complete_job
from app.storage.step_repository import save_step
from app.storage.approval_repository import create_approval, get_approval_by_step


def run(
    service: str,
    job: dict | None = None,
    run_data: dict | None = None,
) -> str | None:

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
            "jobs:read",
            "jobs:requeue",
        ],

        "agent_scopes": [
            "logs:read",
            "runbook:read",
        ],

        "allowed_services": [
            "payment",
            "order",
            "agent-runtime",
        ],

        "requested_service": service,

        "worker_mode": job is not None,
    }

    llm = create_chat_llm() or FakeLLM()

    control_plane = ControlPlane(llm.max_tokens, llm.timeout_seconds)

    # 재개할 단계에 저장된 승인 기록
    approval = None

    # Checkpoint 복원
    if job is not None:

        if run_data is None or run_data["id"] != job["run_id"]:

            raise ValueError("Invalid checkpoint")

        context = run_data["context"]

        control_plane.step = run_data["current_step"]

        control_plane.used_tokens = run_data["used_tokens"]

        print(
            f"[RESUME] Current step: "
            f"{control_plane.step}"
        )

        print(
            f"[RESUME] Used tokens: "
            f"{control_plane.used_tokens}"
        )

        # 답변과 완료 상태를 따로 저장하던 이전 버전에서 답변만 저장된 경우
        history = context["history"]

        if history and history[-1]["type"] == "finish":

            print("[RESUME] Using saved answer")

            answer = history[-1]["answer"]

            complete_job(job, answer)

            return answer

        # 최초 실행 시 승인 실습 모드 설정
        if control_plane.step == 0:

            context["propose_ticket"] = (
                service in ("payment", "agent-runtime")
                and os.getenv("APPROVAL_LAB") == "1"
            )

        # 티켓 생성 요청 권한 추가
        if (
            service in ("payment", "agent-runtime")
            and context.get("propose_ticket")
        ):

            execution_context["agent_scopes"].append(
                "ticket:create"
            )

            # 실패한 작업의 재실행은 실제 Worker 로그를 분석할 때만 제안한다.
            if service == "agent-runtime":

                execution_context["agent_scopes"] += [
                    "jobs:read",
                    "jobs:requeue",
                ]

        print(
            f"[APPROVAL MODE] "
            f"{context.get('propose_ticket', False)}"
        )

        # 이전 Worker가 승인을 요청한 단계인지 확인
        approval = get_approval_by_step(
            run_id=job["run_id"],
            step_number=control_plane.step + 1,
        )

    llm.start(
        run_id=job["run_id"] if job is not None else None,
        scopes=execution_context["agent_scopes"],
        deadline=control_plane.deadline,
    )

    while True:

        # 1. 실행 예산 검사 (승인된 행동을 실행할 때는 LLM을 호출하지 않는다)
        control_plane.before_llm_call(
            token_budget=(
                0 if approval is not None else llm.estimate_tokens(context)
            )
        )

        step = control_plane.step

        # 2. 승인 기록이 있으면 저장된 행동을 그대로 사용
        # 제안에 쓴 토큰은 승인을 요청할 때 저장했다.
        if approval is not None:

            print(f"[APPROVAL] {approval['status']} {approval['id']}")

            raw_action = {
                "type": "tool_call",
                "name": approval["tool_name"],
                "arguments": approval["arguments"],
            }

        # 승인 기록이 없으면 LLM에게 다음 행동 요청
        else:

            raw_action = llm.decide(context)

            control_plane.record_tokens(llm.used_tokens)

        # 3. 실행 시간 검사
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

            # 최종 실행 단계와 완료 상태를 함께 DB 저장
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

        try:

            result = execute_tool(
                action,
                execution_context,
                control_plane.deadline,
                approval=approval,
            )

        # 사용자 승인이 필요한 경우
        except ApprovalRequired as pending:

            if job is None:

                raise

            # 승인 요청 DB 저장
            approval = create_approval(
                job=job,
                step_number=step,
                action=pending.action,
                used_tokens=control_plane.used_tokens,
            )

            print(f"[APPROVAL ID] {approval['id']}")

            print(f"[WAITING_APPROVAL] STEP {step}")

            # 아직 실행이 완료되지 않았으므로
            # save_step을 호출하지 않고 종료
            return None

        # 승인은 해당 단계에서 한 번만 사용
        approval = None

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

        elif action["name"] == "create_ticket":

            context["ticket"] = result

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

            # 기존 장애 발생 실험
            if os.getenv("CRASH_AFTER_STEP") == str(step):

                print(
                    f"[CRASH] STEP {step} 이후 강제 종료",
                    flush=True,
                )

                os._exit(1)