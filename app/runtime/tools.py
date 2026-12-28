from app.storage import ticket_repository


def search_logs(service: str) -> list[str]:
    logs = {
        "payment": [
            "ERROR: Database connection timeout",
            "ERROR: Failed to acquire connection",
            "ERROR: Payment processing failed",
        ],
        "order": [
            "ERROR: External API timeout",
            "ERROR: Order creation failed",
        ],
    }

    return logs.get(service, [])


def get_runbook(topic: str) -> str:
    runbooks = {
        "database_timeout": (
            "Check database connection pool usage "
            "and slow queries."
        ),
        "external_api_timeout": (
            "Check external API availability "
            "and network latency."
        ),
    }

        # runbooks.get(key값, default value)
    return runbooks.get(topic, "Runbook not found")

def create_ticket(
    team: str,
    title: str,
    priority: str,
    idempotency_key: str | None = None,
) -> dict:

    # Worker 환경에서는 승인 기록의 키로 DB에 한 번만 생성
    if idempotency_key is not None:

        ticket = ticket_repository.create_ticket(
            idempotency_key=idempotency_key,
            title=title,
            team=team,
            priority=priority,
        )

        # 실행 이력에 저장할 수 있도록 JSON 형식으로 변환
        return {
            "ticket_id": str(ticket["id"]),
            "team": ticket["team"],
            "title": ticket["title"],
            "priority": ticket["priority"],
            "status": ticket["status"],
        }

    # CLI 환경에서는 모의 결과 반환
    return {
        "ticket_id": "TICKET-001",
        "team": team,
        "title": title,
        "priority": priority,
        "status": "CREATED"
    }