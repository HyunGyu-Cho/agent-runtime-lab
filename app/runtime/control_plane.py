import time


class ControlPlane:

    def __init__(self, max_tokens: int = 2000, timeout_seconds: float = 30):

        # 실행 정책
        self.max_steps = 5
        self.max_tokens = max_tokens
        self.timeout_seconds = timeout_seconds

        # 현재 사용량
        self.step = 0
        self.used_tokens = 0

        # 종료 시각 설정
        self.deadline = time.monotonic() + self.timeout_seconds

    def check_deadline(self):

        if time.monotonic() >= self.deadline:
            raise TimeoutError("Deadline exceeded")

    def before_llm_call(self, token_budget: int):

        self.check_deadline()

        if self.step >= self.max_steps:
            raise RuntimeError("Step budget exceeded")

        if self.used_tokens + token_budget > self.max_tokens:
            raise RuntimeError("Token budget exceeded")

        self.step += 1

    def record_tokens(self, tokens: int):

        self.used_tokens += tokens

        if self.used_tokens > self.max_tokens:
            raise RuntimeError("Token budget exceeded")