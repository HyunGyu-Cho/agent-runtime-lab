import time

import pytest

from app.runtime.control_plane import ControlPlane


# 1. 정상적인 실행
def test_normal_execution():

    control_plane = ControlPlane()

    control_plane.before_llm_call(token_budget=100)
    control_plane.record_tokens(100)

    assert control_plane.step == 1
    assert control_plane.used_tokens == 100


# 2. 최대 실행 횟수 초과
def test_step_budget_exceeded():

    control_plane = ControlPlane()

    control_plane.max_steps = 2

    control_plane.before_llm_call(token_budget=100)
    control_plane.before_llm_call(token_budget=100)

    with pytest.raises(
        RuntimeError,
        match="Step budget exceeded",
    ):
        control_plane.before_llm_call(token_budget=100)


# 3. LLM 호출 전 토큰 예산 초과
def test_token_budget_exceeded():

    control_plane = ControlPlane()

    control_plane.max_tokens = 200

    control_plane.before_llm_call(token_budget=100)
    control_plane.record_tokens(100)

    with pytest.raises(
        RuntimeError,
        match="Token budget exceeded",
    ):
        control_plane.before_llm_call(token_budget=150)


# 4. 실제 사용 토큰 초과
def test_actual_token_exceeded():

    control_plane = ControlPlane()

    control_plane.max_tokens = 200

    with pytest.raises(
        RuntimeError,
        match="Token budget exceeded",
    ):
        control_plane.record_tokens(300)


# 5. 전체 실행 제한시간 초과
def test_deadline_exceeded():

    control_plane = ControlPlane()

    control_plane.deadline = time.monotonic() - 1

    with pytest.raises(
        TimeoutError,
        match="Deadline exceeded",
    ):
        control_plane.check_deadline()