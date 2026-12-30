import os
import random
import time
import threading

from uuid import uuid4

from app.events import emit
from app.runtime.agent import run
from app.runtime.llm import LLMUnavailableError, create_chat_llm
from app.runtime.tool_process import ToolTimeoutError
from app.storage.database import close_pool, is_transient, open_pool
from app.storage.step_repository import JobOwnershipLostError
from app.storage.run_repository import get_run

from app.storage.job_repository import (
    claim_job,
    fail_job,
    renew_lease,
    retry_job,
    recover_expired_jobs,
)


WORKER_DELAY = float(os.getenv("WORKER_DELAY", "0"))

HEARTBEAT_INTERVAL = 10

# 빈 큐를 볼 때마다 쉬는 시간을 두 배로 늘린다.
IDLE_WAIT_MIN = 0.05

IDLE_WAIT_MAX = 1.0

# Job을 하나씩 처리하므로 1개로 충분하다. Heartbeat와 겹치면 잠시 기다린다.
# 늘리면 Worker 수를 곱한 값이 DB 연결 한도를 넘지 않는지 확인한다.
POOL_SIZE = int(os.getenv("WORKER_DB_POOL_SIZE", "1"))


# Heartbeat 전용 스레드
def heartbeat_loop(
    job: dict,
    stop_event: threading.Event,
    lease_lost: threading.Event,
):

    print(
        f"[HEARTBEAT STARTED] "
        f"TID={threading.get_native_id()}"
    )

    while not stop_event.wait(HEARTBEAT_INTERVAL):

        try:

            renewed = renew_lease(job)

            if not renewed:

                print("[HEARTBEAT] Lease lost")

                lease_lost.set()

                break

            print("[HEARTBEAT] Lease renewed")

        except Exception as error:

            print(f"[HEARTBEAT ERROR] {error}")

            lease_lost.set()

            break

    print("[HEARTBEAT STOPPED]")


# 하나의 Job 처리 및 측정
def process_job(job: dict) -> None:

    started = time.perf_counter()

    # 결과를 저장하지 못하고 예외가 나면 이 값이 기록된다.
    outcome = "not_saved"

    error_type = None

    try:

        outcome, error_type = execute_job(job)

    except Exception as error:

        error_type = type(error).__name__

        raise

    finally:

        # 오류 원문에는 접속 정보가 있을 수 있어 예외 종류만 기록
        emit(
            "job_finished",
            job_id=job["id"],
            run_id=job["run_id"],
            worker_id=job["worker_id"],
            attempt=job["attempts"],
            outcome=outcome,
            error_type=error_type,
            processing_seconds=round(time.perf_counter() - started, 6),
        )


# Job 실행 후 결과와 예외 종류 반환
def execute_job(job: dict) -> tuple[str, str | None]:

    print(f"\n[PID] {os.getpid()}")
    print(f"[MAIN TID] {threading.get_native_id()}")
    print(f"[JOB ID] {job['id']}")
    print(f"[RUN ID] {job['run_id']}")
    print(f"[ATTEMPT] {job['attempts']}")

    # 스레드 간 신호 전달 객체
    stop_event = threading.Event()

    lease_lost = threading.Event()

    # Heartbeat 스레드 생성
    heartbeat_thread = threading.Thread(
        target=heartbeat_loop,
        args=(job, stop_event, lease_lost),
        daemon=True,
    )

    heartbeat_thread.start()

    result = None

    error_message = None

    error_type = None

    transient = False

    try:

        # Run 조회
        run_data = get_run(job["run_id"])

        if run_data is None:

            raise RuntimeError("Run not found")

        service = run_data["service"]

        print(f"[SERVICE] {service}")

        # 실험용 지연
        if WORKER_DELAY > 0:

            print(f"[DELAY] {WORKER_DELAY} seconds")

            lease_lost.wait(WORKER_DELAY)

        # 작업 소유권 확인
        if lease_lost.is_set():

            print("[WORKER] Execution stopped")

            return "lease_lost", None

        # Agent Runtime 실행
        result = run(
            service=service,
            job=job,
            run_data=run_data,
        )

        # 승인 대기 상태인 경우
        if result is None:

            print(
                "[WORKER] Waiting for approval, "
                "job released"
            )

            # complete_job을 호출하지 않고 종료
            return "waiting_approval", None

    except JobOwnershipLostError as error:

        print(f"[FENCING] {error}")

        lease_lost.set()

        return "lease_lost", type(error).__name__

    except Exception as error:

        error_type = type(error).__name__

        # 도구 시간 초과처럼 메시지가 없는 예외는 이름을 저장
        error_message = str(error) or error_type

        transient = (
            is_transient(error)
            or isinstance(error, (ToolTimeoutError, LLMUnavailableError))
        )

        print(f"[JOB ERROR] {error_message}")

    finally:

        # Heartbeat 종료 신호
        stop_event.set()

        # Heartbeat 스레드 종료 대기
        heartbeat_thread.join()

    # 답변을 저장할 때 Job도 완료됐다.
    # 그 직후 Heartbeat가 소유권을 잃었다고 판단해도 완료가 맞다.
    if result is not None:

        print("[JOB COMPLETED]")

        return "completed", None

    # 소유권 상실 시 결과 저장 중단
    if lease_lost.is_set():

        print("[WORKER] Job ownership unavailable")

        return "lease_lost", error_type

    # 일시적 DB·LLM 오류와 조회 도구 시간 초과는 저장된 단계부터 다시 실행하도록 예약
    if transient:

        if retry_job(job, error_message) == "QUEUED":

            print("[JOB RETRY SCHEDULED]")

            return "retry", error_type

        print("[JOB FAILED]")

        return "failed", error_type

    # 작업 실패 처리
    fail_job(job, error_message)

    print("[JOB FAILED]")

    return "failed", error_type


# Worker 메인 루프
def main():

    # LLM 설정이 잘못됐으면 Job을 가져가 실패시키기 전에 멈춘다.
    create_chat_llm()

    open_pool(POOL_SIZE)

    try:
        work_loop()
    finally:
        close_pool()


def work_loop():

    worker_id = f"worker-{uuid4()}"

    print("===== WORKER STARTED =====")

    print(f"[PID] {os.getpid()}")

    print(f"[WORKER ID] {worker_id}")

    print(
        f"[APPROVAL_LAB] "
        f"{os.getenv('APPROVAL_LAB', '0')}"
    )

    idle_wait = IDLE_WAIT_MIN

    while True:

        try:

            # 1. Lease가 만료된 Job 복구
            recovered = recover_expired_jobs()

            if recovered > 0:

                print(
                    f"[RECOVERY] {recovered} "
                    f"expired jobs processed"
                )

            # 2. 새로운 Job 가져오기
            job = claim_job(worker_id)

            # 3. 작업이 없으면 대기
            if job is None:

                # Worker들이 한꺼번에 깨어나지 않도록 무작위로 줄인다.
                time.sleep(idle_wait * random.uniform(0.5, 1))

                idle_wait = min(idle_wait * 2, IDLE_WAIT_MAX)

                continue

            idle_wait = IDLE_WAIT_MIN

            # 4. Job 실행
            process_job(job)

        except Exception as error:

            print(f"[WORKER ERROR] {error}")

            time.sleep(1)


if __name__ == "__main__":
    main()