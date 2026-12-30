import pytest

from app.storage.state_machine import validate_transition


ALL_STATUSES = [
    "QUEUED",
    "RUNNING",
    "WAITING_APPROVAL",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
]

TERMINAL_STATUSES = [
    "COMPLETED",
    "CANCELLED",
]


# 1. 승인 관련 정상 전이
@pytest.mark.parametrize(
    ("current_status", "next_status"),
    [
        ("RUNNING", "WAITING_APPROVAL"),
        ("WAITING_APPROVAL", "QUEUED"),
        ("WAITING_APPROVAL", "CANCELLED"),
        # 승인받은 재실행
        ("FAILED", "QUEUED"),
    ],
)
def test_approval_transition_allowed(current_status, next_status):

    validate_transition(current_status, next_status)


# 2. 진행 중인 상태의 잘못된 전이 차단
@pytest.mark.parametrize(
    ("current_status", "next_status"),
    [
        ("QUEUED", "QUEUED"),
        ("QUEUED", "WAITING_APPROVAL"),
        ("QUEUED", "COMPLETED"),
        ("QUEUED", "FAILED"),
        ("RUNNING", "RUNNING"),
        ("WAITING_APPROVAL", "WAITING_APPROVAL"),
        ("WAITING_APPROVAL", "RUNNING"),
        ("WAITING_APPROVAL", "COMPLETED"),
        ("WAITING_APPROVAL", "FAILED"),
        ("FAILED", "FAILED"),
        ("FAILED", "RUNNING"),
        ("FAILED", "WAITING_APPROVAL"),
        ("FAILED", "COMPLETED"),
        ("FAILED", "CANCELLED"),
    ],
)
def test_invalid_transition_rejected(current_status, next_status):

    with pytest.raises(
        ValueError,
        match=f"^Invalid transition: {current_status} -> {next_status}$",
    ):
        validate_transition(current_status, next_status)


# 3. 종료 상태에서 나가는 모든 전이 차단
@pytest.mark.parametrize("current_status", TERMINAL_STATUSES)
@pytest.mark.parametrize("next_status", ALL_STATUSES)
def test_terminal_transition_rejected(current_status, next_status):

    with pytest.raises(
        ValueError,
        match=f"^Invalid transition: {current_status} -> {next_status}$",
    ):
        validate_transition(current_status, next_status)


# 4. 정의되지 않은 현재 상태 차단
def test_unknown_current_status_rejected():

    with pytest.raises(ValueError, match="^Unknown status: UNKNOWN$"):
        validate_transition("UNKNOWN", "QUEUED")


# 5. 정의되지 않은 다음 상태 차단
def test_unknown_next_status_rejected():

    with pytest.raises(
        ValueError,
        match="^Invalid transition: RUNNING -> UNKNOWN$",
    ):
        validate_transition("RUNNING", "UNKNOWN")
