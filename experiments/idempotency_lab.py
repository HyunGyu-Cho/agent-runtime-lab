import threading

from uuid import uuid4
from concurrent.futures import ThreadPoolExecutor

from app.storage.ticket_repository import create_ticket
from app.storage.database import get_connection


REQUEST_COUNT = 10

IDEMPOTENCY_KEY = f"{uuid4()}:3:create_ticket"

barrier = threading.Barrier(REQUEST_COUNT)


def send_request(request_id: int):

    # 모든 스레드가 준비될 때까지 대기
    barrier.wait(timeout=10)

    ticket = create_ticket(
        idempotency_key=IDEMPOTENCY_KEY,
        title="Database connection timeout",
        team="database",
        priority="HIGH",
    )

    print(
        f"[REQUEST {request_id:02d}] "
        f"TID={threading.get_native_id()} "
        f"Ticket ID={ticket['id']}"
    )

    return ticket["id"]


def main():

    print("===== IDEMPOTENCY TEST =====")

    print(f"[REQUEST COUNT] {REQUEST_COUNT}")
    print(f"[KEY] {IDEMPOTENCY_KEY}")

    # 스레드 10개로 동시 요청
    with ThreadPoolExecutor(
        max_workers=REQUEST_COUNT
    ) as executor:

        results = list(
            executor.map(
                send_request,
                range(1, REQUEST_COUNT + 1),
            )
        )

    # 중복 UUID 제거
    unique_ids = set(results)

    # 실제 DB 저장 건수 확인
    with get_connection() as conn:

        with conn.cursor() as cursor:

            cursor.execute(
                """
                SELECT COUNT(*)
                FROM tickets
                WHERE idempotency_key = %s
                """,
                (IDEMPOTENCY_KEY,),
            )

            db_count = cursor.fetchone()[0]

    print("\n===== TEST RESULT =====")

    print(f"Total requests : {len(results)}")
    print(f"Unique IDs     : {len(unique_ids)}")
    print(f"DB rows        : {db_count}")

    if (
        len(results) == REQUEST_COUNT
        and len(unique_ids) == 1
        and db_count == 1
    ):
        print("[PASS] Idempotency guaranteed for this test")

    else:
        print("[FAIL] Idempotency violation")


if __name__ == "__main__":
    main()