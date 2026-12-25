class FakeLLM:

    def decide(self, context: dict) -> dict:

        service = context["service"]
        logs = context["logs"]
        manual = context["manual"]

        # 1. 로그 조회
        if logs is None:

            return {
                "type": "tool_call",
                "name": "search_logs",
                "arguments": {
                    "service": service
                }
            }

        # 2. 로그가 없는 경우
        if not logs:

            return {
                "type": "finish",
                "answer": "No logs found"
            }

        # 3. 매뉴얼 조회
        if manual is None:

            log_text = "\n".join(logs)

            if "Database connection timeout" in log_text:

                topic = "database_timeout"

            elif "External API timeout" in log_text:

                topic = "external_api_timeout"

            else:

                return {
                    "type": "finish",
                    "answer": "Unknown error type"
                }

            return {
                "type": "tool_call",
                "name": "get_runbook",
                "arguments": {
                    "topic": topic
                }
            }

        # 4. 티켓 생성 제안
        if (
            context.get("propose_ticket")
            and service == "payment"
            and not context.get("ticket")
        ):

            return {
                "type": "tool_call",
                "name": "create_ticket",
                "arguments": {
                    "title": "Database connection timeout",
                    "team": "infra",
                    "priority": "HIGH"
                }
            }

        # 5. 최종 보고서 생성
        log_text = "\n".join(logs)

        return {
            "type": "finish",
            "answer": (
                f"[Incident Report]\n\n"
                f"Service: {service}\n\n"
                f"Logs:\n{log_text}\n\n"
                f"Runbook:\n{manual}"
            )
        }