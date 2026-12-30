ALLOWED_TRANSITIONS = {

    "QUEUED": {
        "RUNNING",
        "CANCELLED",
    },

    "RUNNING": {
        "COMPLETED",
        "FAILED",
        "CANCELLED",
        "QUEUED",
        "WAITING_APPROVAL",
    },

    "WAITING_APPROVAL": {
        "QUEUED",
        "CANCELLED",
    },

    "COMPLETED": set(),

    # 승인받은 재실행만 사용한다. (recovery_repository.py)
    "FAILED": {
        "QUEUED",
    },

    "CANCELLED": set(),
}


def validate_transition(
    current_status: str,
    next_status: str,
) -> None:

    # 현재 상태가 정의되어 있는지 확인
    if current_status not in ALLOWED_TRANSITIONS:

        raise ValueError(
            f"Unknown status: {current_status}"
        )

    # 변경 가능한 상태 목록 조회
    allowed = ALLOWED_TRANSITIONS[current_status]

    # 상태 전이 가능 여부 검사
    if next_status not in allowed:

        raise ValueError(
            f"Invalid transition: "
            f"{current_status} -> {next_status}"
        )