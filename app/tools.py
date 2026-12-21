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