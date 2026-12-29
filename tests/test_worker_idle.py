import pytest

from app import worker


# Job을 순서대로 돌려주고, 쉬려고 한 시간을 기록한다.
def run_loop(monkeypatch, results, ratio=1.0):

    results = iter(results)

    waits = []

    def claim(worker_id):

        # 결과가 떨어지면 무한 반복을 끝낸다.
        result = next(results, KeyboardInterrupt())

        if isinstance(result, BaseException):
            raise result

        return result

    monkeypatch.setattr(worker, "recover_expired_jobs", lambda: 0)

    monkeypatch.setattr(worker, "claim_job", claim)

    monkeypatch.setattr(worker, "process_job", lambda job: None)

    monkeypatch.setattr(worker.time, "sleep", waits.append)

    monkeypatch.setattr(
        worker.random, "uniform",
        lambda low, high: low + (high - low) * ratio,
    )

    with pytest.raises(KeyboardInterrupt):
        worker.work_loop()

    return waits


def test_wait_doubles_up_to_the_limit(monkeypatch):

    waits = run_loop(monkeypatch, [None] * 8)

    assert waits == pytest.approx([0.05, 0.1, 0.2, 0.4, 0.8, 1, 1, 1])


def test_wait_starts_over_after_a_job(monkeypatch):

    waits = run_loop(monkeypatch, [None, None, None, {"id": 1}, None, None])

    assert waits == pytest.approx([0.05, 0.1, 0.2, 0.05, 0.1])


# 무작위 값이 가장 작아도 절반은 쉰다.
def test_wait_is_never_shorter_than_half(monkeypatch):

    waits = run_loop(monkeypatch, [None] * 7, ratio=0)

    assert waits == pytest.approx([0.025, 0.05, 0.1, 0.2, 0.4, 0.5, 0.5])


# DB 장애 중에 짧은 간격으로 다시 접속하지 않는다.
def test_error_always_waits_one_second(monkeypatch):

    waits = run_loop(
        monkeypatch, [RuntimeError("db down"), RuntimeError("db down"), None]
    )

    assert waits == pytest.approx([1, 1, 0.05])
