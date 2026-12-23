import os
import time

from uuid import uuid4

from app.agent import run
from app.run_repository import get_run
from app.job_repository import (
    claim_job,
    complete_job,
    fail_job,
)


# 실험용 지연 시간
WORKER_DELAY = float(os.getenv("WORKER_DELAY", "0"))


def process_job(job: dict) -> None:

    print(f"\n[PID] {os.getpid()}")
    print(f"[JOB ID] {job['id']}")
    print(f"[RUN ID] {job['run_id']}")
    print(f"[ATTEMPT] {job['attempts']}")

    try:

        run_data = get_run(job["run_id"])

        if run_data is None:
            raise RuntimeError("Run not found")

        service = run_data["service"]
        run_id = run_data["id"]

        print(f"[SERVICE] {service}")

        # 실험용 지연
        if WORKER_DELAY > 0:
            time.sleep(WORKER_DELAY)

        result = run(
            service=service,
            run_id=run_id,
        )

    except Exception as error:

        print(f"[JOB FAILED] {error}")

        fail_job(job, str(error))

    else:

        complete_job(job, result)

        print("[JOB COMPLETED]")


def main():

    worker_id = f"worker-{uuid4()}"

    print("===== WORKER STARTED =====")
    print(f"[PID] {os.getpid()}")
    print(f"[WORKER ID] {worker_id}")

    while True:

        try:

            job = claim_job(worker_id)

            if job is None:
                time.sleep(1)
                continue

            process_job(job)

        except Exception as error:

            print(f"[WORKER ERROR] {error}")

            time.sleep(1)


if __name__ == "__main__":
    main()