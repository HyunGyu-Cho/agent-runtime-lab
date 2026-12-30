import os

from app.runtime import incident_log
from app.storage import recovery_repository, ticket_repository


def search_logs(service: str) -> list[str]:

    # 실제 Worker 로그. 위치는 LLM이 정하거나 볼 수 없다.
    if service == "agent-runtime":
        return incident_log.summarize(os.getenv("INCIDENT_LOG_DIR"))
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
        "db_connection_cut": (
            "Find who terminated the database sessions "
            "(administrator command, failover, idle timeout) "
            "and confirm interrupted jobs were retried."
        ),
        "db_outage": (
            "Check whether the database accepts connections "
            "and restore access. Confirm workers reconnected."
        ),
        "tool_hang": (
            "Find the tool that timed out and check the system it calls. "
            "Rerun jobs that reached the retry limit."
        ),
        "worker_crash": (
            "Check why the worker process died (OOM killer, kill signal) "
            "and confirm its jobs were recovered after the lease expired."
        ),
        "no_incident": "No action is needed.",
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


# 재시도 한도까지 실패한 작업 조회
def list_failed_runs() -> dict:

    return recovery_repository.list_failed_runs()


# 승인받은 작업만 다시 실행 예약
def requeue_runs(run_ids: list[str], idempotency_key: str) -> dict:

    recovery_repository.requeue_runs(idempotency_key, run_ids)

    return {"requeued": len(run_ids)}
