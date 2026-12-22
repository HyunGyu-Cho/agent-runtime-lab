import time

from uuid import uuid4

from app.agent import run
from app.run_repository import get_run
from app.job_repository import (
    claim_job,
    complete_job,
    fail_job,
)


# Worker가 하나의 Job을 처리하는 함수
def process_job(job: dict) -> None:

    print(f"\n[JOB ID] {job['id']}")
    print(f"[RUN ID] {job['run_id']}")
    print(f"[ATTEMPT] {job['attempts']}")

    try:

        # 1. Run 정보 조회
        run_data = get_run(job["run_id"])

        if run_data is None:
            raise RuntimeError("Run not found")

        # 2. 서비스 정보 추출
        service = run_data["service"]

        print(f"[SERVICE] {service}")

        # 3. Agent Runtime 실행
        result = run(service)

    except Exception as error:

        # 4. 실행 실패 처리
        print(f"[JOB FAILED] {error}")

        fail_job(job, str(error))

    else:

        # 5. 실행 성공 처리
        complete_job(job, result)

        print("[JOB COMPLETED]")


# Worker 메인 루프
def main():

    worker_id = f"worker-{uuid4()}"

    print("===== WORKER STARTED =====")
    print(f"[WORKER ID] {worker_id}")

    while True:

        try:

            # 1. Job 획득
            job = claim_job(worker_id)

            # 2. 대기 작업이 없는 경우
            if job is None:
                time.sleep(1)
                continue

            # 3. Job 처리
            process_job(job)

        except Exception as error:

            print(f"[WORKER ERROR] {error}")

            time.sleep(1)


if __name__ == "__main__":
    main()