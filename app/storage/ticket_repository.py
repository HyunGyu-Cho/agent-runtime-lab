import json

from psycopg.rows import dict_row

from app.storage.database import pooled_connection


def create_ticket(
    idempotency_key: str,
    title: str,
    team: str,
    priority: str,
) -> dict:

    with pooled_connection() as conn:

        with conn.cursor(row_factory=dict_row) as cursor:

            # Tool 제한 시간(10초) 뒤에 티켓이 생기지 않도록 먼저 취소한다.
            # 연결 대기 5초 + 쿼리 2개 각 2초
            cursor.execute("SET LOCAL statement_timeout = '2s'")

            # 1. 새로운 티켓 생성 시도
            cursor.execute(
                """
                INSERT INTO tickets (
                    idempotency_key,
                    title,
                    team,
                    priority
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (idempotency_key)
                DO NOTHING
                RETURNING *
                """,
                (
                    idempotency_key,
                    title,
                    team,
                    priority,
                ),
            )

            ticket = cursor.fetchone()

            # 2. 신규 티켓 생성 성공
            if ticket is not None:

                print("[TICKET] Created")

                return ticket

            # 3. 중복 요청인 경우 기존 티켓 조회
            cursor.execute(
                """
                SELECT *
                FROM tickets
                WHERE idempotency_key = %s
                """,
                (idempotency_key,),
            )

            existing_ticket = cursor.fetchone()

            if existing_ticket is None:
                raise RuntimeError("Ticket not found")

            # 4. 기존 요청 내용과 일치하는지 검증
            if (
                existing_ticket["title"] != title
                or existing_ticket["team"] != team
                or existing_ticket["priority"] != priority
            ):
                raise ValueError(
                    "Idempotency key conflict"
                )

            # 5. 기존 티켓 반환
            print("[TICKET] Existing ticket returned")

            return existing_ticket


# 직접 실행 테스트
if __name__ == "__main__":

    for i in range(3):

        print(f"\n===== REQUEST {i + 1} =====")

        ticket = create_ticket(
            idempotency_key="test-run-001:3:create_ticket",
            title="Database connection timeout",
            team="database",
            priority="HIGH",
        )

        print(json.dumps(
            ticket,
            indent=4,
            ensure_ascii=False,
            default=str,
        ))