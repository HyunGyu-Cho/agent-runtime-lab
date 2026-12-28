import json

from app.storage.run_repository import (
    create_run,
    get_run,
    update_run_status,
)

from app.storage.step_repository import (
    save_step,
    get_steps,
)


def main():

    # 1. Run 생성
    created_run = create_run("payment")

    run_id = created_run["id"]

    # 2. 실행 상태 변경
    update_run_status(
        run_id,
        "QUEUED",
        "RUNNING",
    )

    # 3. 실행 전 상태 확인
    print("\n===== BEFORE =====")

    before_run = get_run(run_id)
    before_steps = get_steps(run_id)

    print("Current Step:", before_run["current_step"])
    print("Stored Steps:", len(before_steps))

    # 4. Tool 실행 결과 모사
    action = {
        "type": "tool_call",
        "name": "search_logs",
        "arguments": {
            "service": "payment",
        },
    }

    result = [
        "ERROR: Database connection timeout",
    ]

    context = created_run["context"]
    context["logs"] = result

    # 5. 의도적으로 STEP 2 저장 시도
    print("\n===== TRANSACTION =====")

    try:
        save_step(
            run_id=run_id,
            step_number=2,
            action=action,
            result=result,
            context=context,
            used_tokens=200,
        )

    except RuntimeError as error:
        print("Error:", error)

    # 6. 실행 후 DB 상태 재조회
    print("\n===== AFTER =====")

    after_run = get_run(run_id)
    after_steps = get_steps(run_id)

    print("Current Step:", after_run["current_step"])
    print("Stored Steps:", len(after_steps))
    print("Used Tokens:", after_run["used_tokens"])

    print("\n===== CONTEXT =====")

    print(json.dumps(
        after_run["context"],
        indent=4,
        ensure_ascii=False,
    ))

    # 7. Rollback 검증
    assert after_run == before_run
    assert after_steps == before_steps

    print("\n===== ROLLBACK VERIFIED =====")


if __name__ == "__main__":
    main()